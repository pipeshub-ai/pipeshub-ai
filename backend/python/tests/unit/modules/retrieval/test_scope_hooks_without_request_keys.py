"""A scope an edition adds (``extra_request_scopes``) bounds a request even when the request carries no selection, bound or scope key.

Every consumer of ``resolve_request_scopes`` must honour it the way a search does: the keyword hits, the id checks of the knowledge tools, and
the access check's ancestor read. Without such a scope nothing changes (no extra access query)."""

from __future__ import annotations

import logging
from types import MappingProxyType
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import edition_services
from app.agents.actions.knowledge_graph.ops.scope import ids_within_scope
from app.exceptions.fastapi_responses import Status  # noqa: F401
from app.modules.retrieval.selection_scope import (
    allowed_filters,
    resolve_request_scopes,
)
from app.services.graph_db.interface.graph_db_provider import (
    AccessCheck,
    PermissionVerificationUnavailableError,
)
from app.utils.pattern_match import merge_pattern_match_results

ROWS = {"v-ok": "r-ok", "v-no": "r-no"}


class Rejects:
    def __init__(self, *ids: str) -> None:
        self.ids = set(ids)

    def admits(self, row) -> bool:
        return row.get("id") not in self.ids


def _graph() -> MagicMock:
    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk", "id": "uk"})
    graph.get_accessible_containers = AsyncMock(return_value=None)

    async def accessible(vrids, user_id, org_id, **kw):  # noqa: ANN202
        return {v: ROWS[v] for v in vrids if v in ROWS and all(s.admits({"id": ROWS[v]}) for s in kw.get("scopes") or ())}

    graph.filter_accessible_virtual_record_ids = accessible
    graph.get_records_by_record_ids = AsyncMock(side_effect=lambda record_ids, org_id: [{"id": r, "_key": r, "connectorId": "app-1"} for r in record_ids])

    async def check_access(user_key, org_id, *, node_ids=(), scopes=(), **_):  # noqa: ANN202
        seen = frozenset(node_ids)
        return AccessCheck(node_ids=seen, node_ids_in_scope=frozenset(i for i in seen if all(s.admits({"id": i}) for s in scopes)))

    graph.check_access = AsyncMock(side_effect=check_access)
    return graph


async def _merge(filters: dict, hook: list) -> list[dict]:
    blob = AsyncMock()
    blob.config_service = AsyncMock()
    blob.config_service.get_config = AsyncMock(return_value={})
    with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=hook)), \
         patch("app.utils.pattern_match._excluded_demo_apps", AsyncMock(return_value=frozenset())), \
         patch("app.utils.pattern_match.is_searchable_record", return_value=True), \
         patch("app.utils.pattern_match._viewer_email_for", AsyncMock(return_value=None)):
        return await merge_pattern_match_results(
            raw_records=[{"virtual_record_id": v} for v in ROWS], virtual_record_id_to_result={}, user_id="u", org_id="o", blob_store=blob,
            graph_provider=_graph(), is_multimodal_llm=False, logger_instance=MagicMock(), filters=filters,
        )


class TestKeywordHits:
    async def test_a_whole_app_keyword_search_honours_a_scope_the_hook_returns(self) -> None:
        out = await _merge({"apps": ["app-1"]}, [Rejects("r-no")])
        assert [r["virtual_record_id"] for r in out] == ["v-ok"]

    async def test_without_a_hook_scope_both_hits_stay(self) -> None:
        out = await _merge({"apps": ["app-1"]}, [])
        assert sorted(r["virtual_record_id"] for r in out) == ["v-no", "v-ok"]


class TestIdChecks:
    async def test_ids_within_scope_honours_a_scope_the_hook_returns_without_a_scope_key(self) -> None:
        graph = _graph()
        state = {"filters": {}}
        with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[Rejects("r-no")])):
            assert await ids_within_scope(state, graph, "uk", "o", ["r-ok", "r-no"]) == {"r-ok"}

    async def test_without_a_hook_scope_the_ids_are_returned_with_no_access_query(self) -> None:
        graph = _graph()
        with patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[])):
            assert await ids_within_scope({"filters": {}}, graph, "uk", "o", ["r-ok", "r-no"]) == {"r-ok", "r-no"}
        graph.check_access.assert_not_awaited()


class TestPartialBoundFamily:
    def test_a_family_that_names_one_target_still_gives_all_three(self) -> None:
        with patch("app.modules.retrieval.selection_scope.EXTRA_BOUND_FILTER_KEYS", {"extraRecords": "records"}):
            assert allowed_filters({"extraRecords": []}) == [{"apps": [], "recordGroups": [], "records": []}]

    async def test_resolving_a_request_with_an_empty_partial_bound_admits_nothing_and_does_not_raise(self) -> None:
        with patch("app.modules.retrieval.selection_scope.EXTRA_BOUND_FILTER_KEYS", {"extraRecords": "records"}), \
             patch.object(edition_services, "extra_request_scopes", AsyncMock(return_value=[])):
            _, scopes = await resolve_request_scopes(_graph(), "uk", "o", {"extraRecords": []})
        assert len(scopes) == 1 and not scopes[0].admits({"id": "r-ok", "connectorId": "app-1", "groupIds": []})


class TestAncestorReadFailure:
    async def test_a_failing_ancestor_read_is_a_check_that_could_not_answer(self) -> None:
        from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

        provider = Neo4jProvider.__new__(Neo4jProvider)
        provider.logger = MagicMock()
        provider._kh_v3_accessible_rows = AsyncMock(return_value=[{"id": "n1", "vrid": None, "connectorId": "a", "groupIds": []}])

        class Above:
            needs_ancestors = True

            def admits(self, row) -> bool:
                return True

        with patch.object(edition_services, "row_ancestors", AsyncMock(side_effect=RuntimeError("driver text must not escape"))):
            with pytest.raises(PermissionVerificationUnavailableError) as raised:
                await provider.check_access("uk", "o", node_ids=["n1"], scopes=[Above()])
        assert "driver text" not in str(raised.value)


class TestRequestedFiltersHook:
    async def test_a_mapping_the_hook_returns_is_the_request_the_agent_is_resolved_from(self) -> None:
        from app.api.routes.agent import _resolve_turn_filters

        hook = MappingProxyType({"apps": ["app-1"]})
        extension = MagicMock()
        extension.prepare_requested_filters = AsyncMock(return_value=hook)
        extension.prepare_filters = AsyncMock(side_effect=lambda filters, **_: filters)
        with patch("app.api.routes.agent.get_chat_extension", return_value=extension), \
             patch("app.api.routes.agent.prepare_turn_scope", AsyncMock(side_effect=lambda g, u, o, f, **kw: dict(f))):
            resolved = await _resolve_turn_filters(
                agent_id="agentIdPlaceholder", agent_knowledge=[{"connectorId": "app-1"}, {"connectorId": "app-2"}],
                requested_filters={"apps": ["app-2"]}, graph_provider=AsyncMock(), caller_user_id="u", org_id="o", logger=logging.getLogger("t"),
            )
        assert resolved["apps"] == ["app-1"]
