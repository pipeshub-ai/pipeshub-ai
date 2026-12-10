"""The shared consumers of ``resolve_request_scopes`` when a scope an edition adds (decided by ``admits`` alone: no apps,
groups or records to read) is among them. Each must not raise and must admit no row the scope rejects."""

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.modules.retrieval.selection_scope as mod
from app import edition_services
from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    _row_scopes,
    admitted_node_ids,
)
from app.modules.retrieval.selection_scope import (
    SelectionScope,
    candidate_filters,
    resolve_request_scopes,
    selection_scopes,
    unreached_source_ids,
)
from app.services.graph_db.interface.graph_db_provider import AccessCheck

if TYPE_CHECKING:
    from collections.abc import Iterator

ROWS = {
    "r-ok": {"id": "r-ok", "connectorId": "app-1", "groupIds": []},
    "r-no": {"id": "r-no", "connectorId": "app-1", "groupIds": []},
    "r-other": {"id": "r-other", "connectorId": "app-2", "groupIds": []},
}


class Rejects:
    def __init__(self, *ids: str) -> None:
        self.ids = set(ids)

    def admits(self, row) -> bool:
        return row.get("id") not in self.ids


@pytest.fixture(autouse=True)
def _no_edition_scopes() -> "Iterator[None]":
    """What an unextended build resolves, whichever build runs this; a test that wants a scope injects its own."""
    with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[])):
        yield


@pytest.fixture(autouse=True)
def _fresh() -> None:
    mod._memo.clear()


def _graph() -> MagicMock:
    graph = MagicMock()

    async def check_access(user_key, org_id, *, node_ids=(), scopes=(), **_) -> AccessCheck:
        seen = frozenset(i for i in node_ids if i in ROWS)
        return AccessCheck(
            node_ids=seen,
            node_ids_in_scope=frozenset(i for i in seen if all(s.admits(ROWS[i]) for s in scopes)),
        )

    graph.check_access = AsyncMock(side_effect=check_access)
    graph.get_knowledge_hub_access_v3 = AsyncMock(return_value={})
    graph.get_selection_nodes = AsyncMock(return_value={"groups": [], "records": []})
    return graph


def _context(*scopes) -> EntityAccessContext:
    return EntityAccessContext(
        org_id="o", user_key="u", app_level_app_ids=frozenset({"app-1"}), record_level_app_ids=frozenset(),
        record_group_ids=frozenset(), app_names={}, row_scopes=tuple(scopes),
    )


FILTERS = {"projectApps": ["app-1", "app-2"], "apps": ["app-1", "app-2"]}


class TestEntityPermissions:
    async def test_the_limit_keeps_the_scope_and_admits_no_row_it_rejects(self) -> None:
        graph, scope = _graph(), Rejects("r-no")
        with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[scope])):
            row_scopes = await _row_scopes(graph, _context(), FILTERS)
        assert scope in row_scopes
        context = _context(*row_scopes)
        assert context.limited_group_ids == frozenset()
        narrowing = candidate_filters(context.row_scopes)
        assert narrowing is None or all(isinstance(f, dict) for f in narrowing)
        admitted = await admitted_node_ids(graph, context, ["r-ok", "r-no", "r-other"])
        assert admitted == {"r-ok", "r-other"}

    async def test_a_scope_that_rejects_everything_admits_nothing(self) -> None:
        scope = MagicMock()
        scope.admits.return_value = False
        assert await admitted_node_ids(_graph(), _context(scope), ["r-ok", "r-no"]) == frozenset()

    async def test_without_a_row_scope_nothing_changes(self) -> None:
        graph = _graph()
        row_scopes = await _row_scopes(graph, _context(), FILTERS)
        assert all(isinstance(s, SelectionScope) for s in row_scopes)
        assert await admitted_node_ids(graph, _context(*row_scopes), ["r-ok", "r-no", "r-other"]) == {"r-ok", "r-no", "r-other"}


class TestSourceIds:
    async def test_the_sources_a_selection_reaches_in_part_ignore_a_row_scope(self) -> None:
        part = SelectionScope(app_ids=frozenset({"app-1"}), records={"r": ("v", "app-2")})
        assert unreached_source_ids([part, Rejects("x")]) == ["app-2"]
        assert unreached_source_ids([Rejects("x")]) == []
        assert selection_scopes([part, Rejects("x")]) == [part]

    async def test_resolving_a_request_with_a_row_scope_does_not_raise(self) -> None:
        with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[Rejects("r-no")])):
            _, scopes = await resolve_request_scopes(_graph(), "u", "o", FILTERS)
        assert unreached_source_ids(scopes) == []
        assert not all(s.admits(ROWS["r-no"]) for s in scopes)


class TestConnectionHelpers:
    async def test_a_connection_limit_reads_its_own_scope_whatever_a_build_adds(self) -> None:
        graph = _graph()
        graph.get_user_by_user_id = AsyncMock(return_value={"_key": "ukey"})
        limit = {"apps": ["app-1"], "recordGroups": [], "records": []}
        plain = await mod.connection_coverage(graph, "u", "o", limit)
        mod._memo.clear()
        with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[Rejects("x")])):
            with_scope = await mod.connection_coverage(graph, "u", "o", limit)
        assert with_scope == plain == (frozenset({"app-1"}), frozenset())
