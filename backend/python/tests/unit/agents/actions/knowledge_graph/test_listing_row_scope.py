"""`knowledgegraph__list_files` when a scope an edition adds (decided by ``admits`` alone, with no apps or groups to
read) bounds the turn: it does not raise, and names no row the scope rejects."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import pytest

from app import edition_services
from app.agents.actions.knowledge_graph.ops.listing import execute_list_files
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.interface.graph_db_provider import AccessCheck

from ..kh_listing_stub import node, stub_listing

USER_KEY = "user-key-1"
VISIBLE = {
    "kb-hr": [node("hr-1", "budget policy", origin="COLLECTION"), node("hr-2", "budget faq", origin="COLLECTION")],
    "kb-finance": [node("fin-1", "budget plan", origin="COLLECTION")],
}


class Rejects:
    """Admits every row except those named."""

    def __init__(self, *ids: str) -> None:
        self.ids = set(ids)

    def admits(self, row) -> bool:
        return row.get("id") not in self.ids


def _graph() -> MagicMock:
    graph = create_autospec(ArangoHTTPProvider, instance=True)
    stub_listing(graph, USER_KEY, VISIBLE)
    owner = {row["id"]: app_id for app_id, rows in VISIBLE.items() for row in rows} | {a: a for a in VISIBLE}

    def check(_user_key, _org_id, node_ids=(), scopes=(), **_) -> AccessCheck:
        seen = frozenset(i for i in node_ids if i in owner)
        inside = frozenset(i for i in seen if all(s.admits({"id": i, "connectorId": owner[i]}) for s in scopes or ()))
        return AccessCheck(node_ids=seen, node_ids_in_scope=inside)

    graph.check_access.side_effect = check
    return graph


def _state(graph: MagicMock, filters: dict[str, Any]) -> dict[str, Any]:
    return {
        "graph_provider": graph, "org_id": "org-1", "user_id": "user-ext-1", "apps": [], "kb": ["kb-hr", "kb-finance"],
        "filters": filters, "logger": logging.getLogger("test.kg_listing"),
    }


def _ids(text: str) -> set[str]:
    return {part.split("=", 1)[1].split()[0] for part in text.split("|") if "_id=" in part}


BOUND = {"apps": [], "kb": ["kb-hr", "kb-finance"], "projectApps": ["kb-hr", "kb-finance"]}


@pytest.mark.parametrize("query", ["budget", None])
async def test_a_row_scope_bounding_the_turn_does_not_raise_and_names_nothing_it_rejects(query) -> None:
    scope = Rejects("hr-2", "fin-1")
    with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[scope])):
        ok, text = await execute_list_files(_state(_graph(), dict(BOUND)), query=query)
    assert ok is True
    assert not _ids(text) & {"hr-2", "fin-1"}
    if query:
        assert _ids(text) == {"hr-1"}


async def test_a_row_scope_that_rejects_everything_names_nothing() -> None:
    scope = MagicMock()
    scope.admits.return_value = False
    with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[scope])):
        ok, text = await execute_list_files(_state(_graph(), dict(BOUND)), query="budget")
    assert ok is True
    assert not _ids(text)


async def test_without_a_row_scope_the_listing_is_what_it_was() -> None:
    with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[])):
        ok, text = await execute_list_files(_state(_graph(), dict(BOUND)), query="budget")
    assert ok is True
    assert _ids(text) == {"hr-1", "hr-2", "fin-1"}


@pytest.mark.parametrize("query", ["budget", None])
async def test_a_row_scope_bounds_a_listing_whose_request_carries_no_scope_key(query) -> None:
    scope = Rejects("hr-2", "fin-1")
    with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[scope])):
        ok, text = await execute_list_files(_state(_graph(), {}), query=query)
    assert ok is True
    assert not _ids(text) & {"hr-2", "fin-1"}
    if query:
        assert _ids(text) == {"hr-1"}


async def test_a_listing_with_no_scope_key_and_no_row_scope_is_what_it_was() -> None:
    with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[])):
        ok, text = await execute_list_files(_state(_graph(), {}), query="budget")
    assert ok is True
    assert _ids(text) == {"hr-1", "hr-2", "fin-1"}
