"""The agent's knowledge tools under a selection below app level.

A content search carries the selection to the retrieval service; the tools
that work per app see the apps it touches; browsing is allowed only inside
it; and the file listing names what the user selected.
"""

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.agents.actions.knowledge_graph.ops.entity_filters as entity_filters
import app.modules.retrieval.selection_scope as selection_scope
from app.agents.actions.knowledge_graph.ops.fetch import _ids_outside_scope
from app.agents.actions.knowledge_graph.ops.scope import (
    SELECTION_ALONE_MESSAGE,
    SELECTION_BROWSE_HINT,
    SELECTION_OUTSIDE_MESSAGE,
    _selection_cursor,
    derive_scope,
    ids_within_scope,
    list_selected_nodes,
    search_scope,
    selection_browse_refusal,
)
from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    EntityAccessError,
)
from app.services.graph_db.interface.graph_db_provider import AccessCheck

if TYPE_CHECKING:
    from collections.abc import Iterator

SELECTION = {
    "apps": ["app-whole"], "kb": [], "records": ["folder-1"],
    "selectionApps": ["app-touched"], "allowedApps": ["app-whole", "app-touched"],
}


@pytest.fixture(autouse=True)
def _clear_memo() -> "Iterator[None]":
    selection_scope._memo.clear()
    yield
    selection_scope._memo.clear()


class TestSearchScope:
    def test_a_selection_is_carried_to_the_retrieval_service(self) -> None:
        scope = search_scope({"filters": SELECTION})
        assert scope.to_filter_groups() == {
            "apps": ["app-whole"], "kb": [], "records": ["folder-1"],
            "allowedApps": ["app-whole", "app-touched"], "selectionApps": ["app-touched"],
        }

    def test_the_universal_agent_searches_its_selection_not_its_sources(self) -> None:
        state = {"is_placeholder_agent": True, "apps": ["every-app"], "kb": ["every-kb"], "filters": SELECTION}
        assert search_scope(state).app_ids == ("app-whole",)

    def test_without_a_selection_the_universal_agent_searches_its_sources(self) -> None:
        state = {"is_placeholder_agent": True, "apps": ["a"], "kb": ["k"], "filters": {"apps": [], "kb": []}}
        scope = search_scope(state)
        assert (scope.app_ids, scope.kb_ids) == (("a",), ("k",))
        assert scope.to_filter_groups() == {"apps": ["a"], "kb": ["k"]}

    def test_a_selection_is_not_narrowed_by_app(self) -> None:
        """Its nodes are not known per app, so the model's narrowing is ignored."""
        scope = search_scope({"filters": SELECTION})
        assert scope.narrow_to(["app-whole"]) is scope

    def test_an_app_only_scope_still_narrows_and_keeps_the_allow_list(self) -> None:
        scope = search_scope({"filters": {"apps": ["a", "b"], "kb": [], "allowedApps": ["a", "b"]}})
        narrowed = scope.narrow_to(["a"])
        assert narrowed.to_filter_groups() == {"apps": ["a"], "kb": [], "allowedApps": ["a", "b"]}

    def test_a_selection_alone_is_not_an_empty_scope(self) -> None:
        assert not search_scope({"filters": {"apps": [], "kb": [], "recordsExact": ["r1"]}}).is_empty()


class TestPerAppScope:
    def test_tools_that_work_per_app_see_the_apps_the_selection_touches(self) -> None:
        state = {"apps": ["every-app"], "kb": ["every-kb"], "filters": SELECTION}
        scope = derive_scope(state)
        assert scope.app_ids == ("app-whole", "app-touched") and scope.kb_ids == ()
        assert not scope.has_selection

    def test_without_a_selection_nothing_changes(self) -> None:
        scope = derive_scope({"apps": ["a"], "kb": ["k"], "filters": {"apps": ["x"], "kb": []}})
        assert (scope.app_ids, scope.kb_ids) == (("a",), ("k",))


def _graph(*, readable=(), inside=(), nodes=None) -> MagicMock:
    graph = MagicMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key"})
    graph.check_access = AsyncMock(return_value=AccessCheck(
        node_ids=frozenset(readable), node_ids_in_scope=frozenset(inside),
    ))
    graph.get_selection_nodes = AsyncMock(return_value={"groups": [], "records": []})
    graph.get_nodes_by_field_in = AsyncMock(side_effect=lambda collection, field, ids, **_: [
        row for row in (nodes or {}).get(collection, []) if row["id"] in ids
    ])
    return graph


class TestBrowsing:
    @pytest.mark.asyncio
    async def test_without_a_selection_browsing_is_not_gated(self) -> None:
        graph = _graph()
        assert await selection_browse_refusal({"filters": {"apps": ["a"]}}, graph, "u", "o", None) is None
        graph.check_access.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_without_a_selection_a_node_outside_the_picked_apps_is_refused(self) -> None:
        graph = _graph(readable={"in-b"}, inside=set())
        state = {"filters": {
            "apps": ["a"], "kb": [], "allowedApps": ["a", "b"], "allowedRecordGroups": [], "allowedRecords": [],
        }}
        assert await selection_browse_refusal(state, graph, "u", "o", "in-b") == SELECTION_OUTSIDE_MESSAGE

    @pytest.mark.asyncio
    async def test_an_unknown_id_and_one_outside_the_limit_read_the_same(self) -> None:
        """Telling them apart would show a connected app what exists beyond its limit."""
        state = {"filters": {"apps": ["a"], "kb": []}}
        outside = await selection_browse_refusal(state, _graph(readable={"in-b"}), "u", "o", "in-b")
        unknown = await selection_browse_refusal(state, _graph(), "u", "o", "Launch SaaS")
        assert outside == unknown == SELECTION_OUTSIDE_MESSAGE
        assert "not a name" in outside

    @pytest.mark.asyncio
    async def test_without_a_selection_a_node_inside_the_picked_apps_may_be_browsed(self) -> None:
        graph = _graph(readable={"in-a"}, inside={"in-a"})
        assert await selection_browse_refusal({"filters": {"apps": ["a"], "kb": []}}, graph, "u", "o", "in-a") is None

    @pytest.mark.asyncio
    async def test_without_a_selection_or_a_pick_browsing_is_not_gated(self) -> None:
        graph = _graph()
        assert await selection_browse_refusal({"filters": {"apps": [], "kb": []}}, graph, "u", "o", "x") is None
        graph.check_access.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_selection_has_no_root_to_browse(self) -> None:
        assert await selection_browse_refusal({"filters": SELECTION}, _graph(), "u", "o", None) == SELECTION_BROWSE_HINT

    @pytest.mark.asyncio
    async def test_a_node_inside_the_selection_may_be_browsed(self) -> None:
        graph = _graph(readable={"folder-1", "sub"}, inside={"sub"})
        assert await selection_browse_refusal({"filters": SELECTION}, graph, "u", "o", "sub") is None
        scopes = graph.check_access.await_args.kwargs["scopes"]
        assert len(scopes) == 2    # the selection and the allow-list

    @pytest.mark.asyncio
    async def test_a_readable_node_outside_the_selection_is_refused(self) -> None:
        graph = _graph(readable={"folder-1", "elsewhere"}, inside=set())
        refusal = await selection_browse_refusal({"filters": SELECTION}, graph, "u", "o", "elsewhere")
        assert refusal == SELECTION_OUTSIDE_MESSAGE


class TestBrowsingARecordSelectedAlone:
    """`recordsExact` selects one record without what is under it."""

    @pytest.mark.asyncio
    async def test_it_has_nothing_to_browse_into(self) -> None:
        graph = _graph(readable={"issue"}, inside={"issue"})
        state = {"filters": {"apps": [], "kb": [], "recordsExact": ["issue"]}}
        assert await selection_browse_refusal(state, graph, "u", "o", "issue") == SELECTION_ALONE_MESSAGE

    @pytest.mark.asyncio
    async def test_it_may_be_browsed_when_a_selected_folder_covers_it_too(self) -> None:
        graph = _graph(readable={"issue"}, inside={"issue"})
        state = {"filters": {"apps": [], "kb": [], "records": ["folder"], "recordsExact": ["issue"]}}
        assert await selection_browse_refusal(state, graph, "u", "o", "issue") is None


class TestListingTheSelection:
    @pytest.mark.asyncio
    async def test_without_a_selection_the_normal_listing_runs(self) -> None:
        graph = _graph()
        assert await list_selected_nodes({"filters": {"apps": ["a"], "kb": []}}, graph, "u", "o") is None
        graph.get_user_by_user_id.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_each_readable_selected_node_is_named_with_its_kind(self) -> None:
        graph = _graph(
            readable={"app-1", "g1", "folder-1", "file-1"},
            nodes={
                "apps": [{"id": "app-1", "name": "Drive"}],
                "recordGroups": [{"id": "g1", "groupName": "Engineering"}],
                "records": [
                    {"id": "folder-1", "recordName": "Specs", "mimeType": "text/directory"},
                    {"id": "file-1", "recordName": "notes.md", "mimeType": "text/markdown"},
                ],
            },
        )
        state = {"filters": {
            "apps": ["app-1"], "kb": ["NO_KB_SELECTED"], "recordGroups": ["g1", "g-denied"],
            "records": ["folder-1"], "recordsExact": ["file-1"],
        }}
        text = await list_selected_nodes(state, graph, "u", "o")
        assert "- Drive [app] id=app-1" in text
        assert "- Engineering [record group] id=g1" in text
        assert "- Specs [folder] id=folder-1" in text
        assert "- notes.md [record] id=file-1 (this item only, nothing under it)" in text
        assert "g-denied" not in text and "NO_KB_SELECTED" not in text

    @pytest.mark.asyncio
    async def test_a_selected_node_outside_an_agents_limit_is_not_offered(self) -> None:
        graph = _graph(
            readable={"folder-a", "folder-b"}, inside={"folder-a"},
            nodes={"records": [
                {"id": "folder-a", "recordName": "A", "mimeType": "text/directory"},
                {"id": "folder-b", "recordName": "B", "mimeType": "text/directory"},
            ]},
        )
        state = {"filters": {
            "apps": [], "kb": [], "records": ["folder-a", "folder-b"],
            "allowedApps": [], "allowedRecordGroups": [], "allowedRecords": ["folder-a"],
        }}
        text = await list_selected_nodes(state, graph, "u", "o")
        assert "- A [folder] id=folder-a" in text and "folder-b" not in text
        assert text.startswith("This conversation is limited to these items:")

    @pytest.mark.asyncio
    async def test_a_selection_with_nothing_readable_says_so(self) -> None:
        text = await list_selected_nodes({"filters": {"records": ["gone"]}}, _graph(), "u", "o")
        assert text == "Nothing this conversation is limited to is available."

    @pytest.mark.asyncio
    async def test_a_long_selection_names_the_first_page_and_a_cursor_for_the_next(self) -> None:
        nodes = [{"id": f"r{i}", "recordName": f"Item {i}", "mimeType": "text/plain"} for i in range(3)]
        graph = _graph(
            readable={node["id"] for node in nodes},
            nodes={"records": nodes},
        )
        state = {"filters": {"records": [node["id"] for node in nodes]}}
        first = await list_selected_nodes(state, graph, "u", "o", page_size=2)
        assert "Item 0" in first and "Item 1" in first and "Item 2" not in first
        assert "showing 1–2 of 3" in first
        cursor = first.split('cursor="', 1)[1].split('"', 1)[0]
        second = await list_selected_nodes(state, graph, "u", "o", cursor=cursor, page_size=2)
        assert "Item 2" in second and "Item 0" not in second
        assert "This is the last page." in second
        assert "cursor=" not in second

    @pytest.mark.asyncio
    async def test_a_selection_that_fits_the_page_has_no_cursor(self) -> None:
        graph = _graph(
            readable={"r0"},
            nodes={"records": [{"id": "r0", "recordName": "Only", "mimeType": "text/plain"}]},
        )
        text = await list_selected_nodes({"filters": {"records": ["r0"]}}, graph, "u", "o", page_size=2)
        assert "cursor=" not in text
        assert text.startswith("This conversation is limited to these items:")

    @pytest.mark.asyncio
    async def test_an_unreadable_cursor_does_not_restart_the_list(self) -> None:
        graph = _graph(
            readable={"r0"},
            nodes={"records": [{"id": "r0", "recordName": "Only", "mimeType": "text/plain"}]},
        )
        text = await list_selected_nodes(
            {"filters": {"records": ["r0"]}}, graph, "u", "o", cursor="not-a-page",
        )
        assert "not a page" in text
        assert "Only" not in text

    @pytest.mark.asyncio
    async def test_a_page_that_lands_on_the_boundary_has_no_next_cursor(self) -> None:
        nodes = [{"id": f"r{i}", "recordName": f"Item {i}", "mimeType": "text/plain"} for i in range(2)]
        graph = _graph(readable={"r0", "r1"}, nodes={"records": nodes})
        text = await list_selected_nodes(
            {"filters": {"records": ["r0", "r1"]}}, graph, "u", "o", page_size=2,
        )
        assert "cursor=" not in text
        assert text.startswith("This conversation is limited to these items:")

    @pytest.mark.asyncio
    async def test_a_cursor_past_the_last_page_does_not_repeat_it(self) -> None:
        nodes = [{"id": f"r{i}", "recordName": f"Item {i}", "mimeType": "text/plain"} for i in range(3)]
        graph = _graph(readable={n["id"] for n in nodes}, nodes={"records": nodes})
        state = {"filters": {"records": [n["id"] for n in nodes]}}
        first = await list_selected_nodes(state, graph, "u", "o", page_size=2)
        cursor = first.split('cursor="', 1)[1].split('"', 1)[0]
        last = await list_selected_nodes(state, graph, "u", "o", cursor=cursor, page_size=2)
        assert "cursor=" not in last
        past = await list_selected_nodes(
            state, graph, "u", "o", cursor=_selection_cursor(4), page_size=2,
        )
        assert past == "There is no further page of this selection."


BOUNDED = {
    "apps": [], "kb": [], "records": ["beta-root"], "selectionApps": ["beta"],
    "allowedApps": ["whole-app"], "allowedRecordGroups": [], "allowedRecords": ["beta-root"],
}


class TestEntityToolsWorkInsideTheLimit:
    """The entity tools reach every app the turn touches and carry the turn's
    limit down, instead of dropping an app a selection or bound covers in part."""

    @pytest.fixture
    def captured(self, monkeypatch: pytest.MonkeyPatch) -> dict:
        seen: dict = {}

        async def fake_context(graph: object, **kwargs: object) -> EntityAccessContext:
            seen.update(kwargs)
            return EntityAccessContext(
                org_id="org", user_key="ukey", app_level_app_ids=frozenset(), record_level_app_ids=frozenset(),
                record_group_ids=frozenset(), app_names={},
            )

        monkeypatch.setattr(entity_filters, "get_entity_access_context", fake_context)
        return seen

    @staticmethod
    def _state(filters: dict) -> dict:
        return {"filters": filters, "graph_provider": MagicMock(), "org_id": "org", "user_id": "u"}

    async def test_a_record_group_selection_keeps_the_app_it_touches(self, captured: dict) -> None:
        filters = {"apps": [], "kb": [], "recordGroups": ["g"], "selectionApps": ["jira"], "strictScope": True}
        await entity_filters.load_entity_access_context(self._state(filters))
        # Before the fix this was [], which a strict turn reads as "reach nothing".
        assert captured["source_ids"] == ["jira"]
        assert captured["strict"] is True
        assert captured["filters"] == filters

    async def test_an_app_a_bound_covers_in_part_is_kept_and_the_bound_carried(self, captured: dict) -> None:
        filters = {**BOUNDED, "apps": ["whole-app", "beta"]}
        await entity_filters.load_entity_access_context(self._state(filters))
        assert captured["source_ids"] == ["whole-app", "beta"]
        assert captured["filters"]["allowedRecords"] == ["beta-root"]

    async def test_without_a_selection_or_a_bound_the_picked_apps_are_the_sources(self, captured: dict) -> None:
        await entity_filters.load_entity_access_context(self._state({"apps": ["a"], "kb": ["k"]}))
        assert captured["source_ids"] == ["a", "k"]

    async def test_a_limit_too_large_to_resolve_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            entity_filters, "get_entity_access_context",
            AsyncMock(side_effect=selection_scope.SelectionTooLargeError()),
        )
        with pytest.raises(EntityAccessError):
            await entity_filters.load_entity_access_context(self._state({"recordGroups": ["g"]}))


class TestReachingARecordByNameOrId:
    """Find-by-name and open-by-id are held to a saved agent's and a project's sources."""

    @pytest.mark.asyncio
    async def test_a_turn_that_picked_nothing_is_not_checked(self) -> None:
        graph = _graph()
        state = {"filters": {"apps": [], "kb": ["NO_KB_SELECTED"]}}
        assert await ids_within_scope(state, graph, "u", "o", ["x", "y"]) == {"x", "y"}
        graph.check_access.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_picked_apps_hold_them_as_they_hold_search(self) -> None:
        """A project's apps narrowed by the picker: an id in another app is not read."""
        graph = _graph(readable={"in-a", "in-b"}, inside={"in-a"})
        state = {"filters": {"apps": ["a"], "kb": ["k", "NO_KB_SELECTED"], "strictScope": True}}
        assert await ids_within_scope(state, graph, "u", "o", ["in-a", "in-b"]) == {"in-a"}
        assert [s.app_ids for s in graph.check_access.await_args.kwargs["scopes"]] == [frozenset({"a", "k"})]

    @pytest.mark.asyncio
    async def test_a_strict_turn_that_picked_nothing_admits_nothing(self) -> None:
        graph = _graph(readable={"x"}, inside=set())
        state = {"filters": {"apps": [], "kb": [], "strictScope": True}}
        assert await ids_within_scope(state, graph, "u", "o", ["x"]) == set()
        assert [s.app_ids for s in graph.check_access.await_args.kwargs["scopes"]] == [frozenset()]

    @pytest.mark.asyncio
    async def test_the_picked_apps_and_an_agent_bound_hold_them_together(self) -> None:
        graph = _graph(readable={"in-a"}, inside={"in-a"})
        state = {"filters": {
            "apps": ["a"], "kb": [], "allowedApps": ["a", "b"], "allowedRecordGroups": [], "allowedRecords": [],
        }}
        assert await ids_within_scope(state, graph, "u", "o", ["in-a"]) == {"in-a"}
        assert [s.app_ids for s in graph.check_access.await_args.kwargs["scopes"]] == [
            frozenset({"a", "b"}), frozenset({"a"}),
        ]

    @pytest.mark.asyncio
    async def test_the_users_own_selection_holds_them(self) -> None:
        graph = _graph(readable={"a1", "b1"}, inside={"a1"})
        state = {"filters": {"apps": [], "kb": [], "records": ["folder-a"]}}
        assert await ids_within_scope(state, graph, "u", "o", ["a1", "b1"]) == {"a1"}
        assert len(graph.check_access.await_args.kwargs["scopes"]) == 1

    @pytest.mark.asyncio
    async def test_a_selection_and_the_bounds_hold_them_together(self) -> None:
        graph = _graph(readable={"beta-root", "dup"}, inside={"beta-root"})
        kept = await ids_within_scope({"filters": BOUNDED}, graph, "u", "o", ["beta-root", "dup"])
        assert kept == {"beta-root"}
        assert len(graph.check_access.await_args.kwargs["scopes"]) == 2

    @pytest.mark.asyncio
    async def test_a_file_attached_to_the_conversation_is_always_readable(self) -> None:
        upload = {"id": "upload-1", "orgId": "o", "origin": "UPLOAD", "connectorId": "attachments_o"}
        graph = _graph(readable={"upload-1"}, inside=set(), nodes={"records": [upload]})
        state = {
            "filters": {"apps": [], "kb": [], "records": ["folder-a"]},
            "attachments": [{"recordId": "upload-1", "virtualRecordId": "v-up"}],
        }
        assert await ids_within_scope(state, graph, "u", "o", ["upload-1", "b1"]) == {"upload-1"}

    @pytest.mark.asyncio
    async def test_a_file_attached_in_an_earlier_turn_is_always_readable(self) -> None:
        """A later turn carries the upload in its history, not in `attachments`;
        it is still part of the conversation, so the scope must not refuse it."""
        upload = {"id": "upload-1", "orgId": "o", "origin": "UPLOAD", "connectorId": "attachments_o"}
        graph = _graph(readable={"upload-1"}, inside=set(), nodes={"records": [upload]})
        state = {
            "filters": {"apps": [], "kb": [], "records": ["folder-a"]},
            "previous_conversations": [
                {"role": "user_query", "attachments": [{"recordId": "upload-1", "virtualRecordId": "v-up"}]},
                {"role": "bot_response"},
            ],
        }
        assert await ids_within_scope(state, graph, "u", "o", ["upload-1", "b1"]) == {"upload-1"}

    @pytest.mark.asyncio
    async def test_an_earlier_attachment_naming_a_record_outside_the_bound_is_refused(self) -> None:
        other = {"id": "secret", "orgId": "o", "origin": "CONNECTOR", "connectorId": "drive-1"}
        graph = _graph(readable={"secret"}, inside=set(), nodes={"records": [other]})
        state = {
            "filters": BOUNDED,
            "previous_conversations": [{"role": "user_query", "attachments": [{"recordId": "secret"}]}],
        }
        assert await ids_within_scope(state, graph, "u", "o", ["secret"]) == set()

    @pytest.mark.asyncio
    async def test_an_attachment_naming_a_record_outside_the_bound_is_refused(self) -> None:
        """The client names an attachment's recordId; a connector record it
        names is not an attachment and stays outside an agent's folder bound."""
        other = {"id": "secret", "orgId": "o", "origin": "CONNECTOR", "connectorId": "drive-1"}
        graph = _graph(readable={"secret"}, inside=set(), nodes={"records": [other]})
        state = {"filters": BOUNDED, "attachments": [{"recordId": "secret", "virtualRecordId": "v-up"}]}
        assert await ids_within_scope(state, graph, "u", "o", ["secret"]) == set()

    @pytest.mark.asyncio
    async def test_another_orgs_chat_attachment_is_not_an_attachment_here(self) -> None:
        theirs = {"id": "up-2", "orgId": "o2", "origin": "UPLOAD", "connectorId": "attachments_o2"}
        graph = _graph(readable=set(), inside=set(), nodes={"records": [theirs]})
        state = {"filters": BOUNDED, "attachments": [{"recordId": "up-2", "virtualRecordId": "v"}]}
        assert await ids_within_scope(state, graph, "u", "o", ["up-2"]) == set()

    @pytest.mark.asyncio
    async def test_a_bound_that_lists_nothing_admits_nothing(self) -> None:
        graph = _graph(readable={"dup"}, inside=set())
        state = {"filters": {"records": ["r"], "projectApps": [], "projectRecordGroups": [], "projectRecords": []}}
        assert await ids_within_scope(state, graph, "u", "o", ["dup"]) == set()
        assert len(graph.check_access.await_args.kwargs["scopes"]) == 2    # the selection and the empty bound


class TestOpeningARecordById:
    """`fetch_record` answers for an id outside a bound as for one that does not exist."""

    @staticmethod
    def _context(filters: dict, graph: MagicMock) -> MagicMock:
        context = MagicMock()
        context.tool_state = {"filters": filters}
        context.graph_provider = graph
        context.user_id, context.org_id = "u", "o"
        return context

    @pytest.mark.asyncio
    async def test_a_turn_that_picked_nothing_asks_the_graph_nothing(self) -> None:
        graph = _graph()
        assert await _ids_outside_scope(self._context({"apps": [], "kb": []}, graph), ["x"]) == []
        graph.get_user_by_user_id.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_record_outside_the_picked_apps_is_refused(self) -> None:
        graph = _graph(readable={"in-a", "in-b"}, inside={"in-a"})
        context = self._context({"apps": ["a"], "kb": []}, graph)
        assert await _ids_outside_scope(context, ["in-a", "in-b"]) == ["in-b"]

    @pytest.mark.asyncio
    async def test_a_whole_app_agent_refuses_a_record_of_another_app(self) -> None:
        """A saved agent on whole apps is bound even when the turn selects nothing."""
        graph = _graph(readable={"in-a", "in-b"}, inside={"in-a"})
        context = self._context(
            {"apps": ["a"], "kb": [], "allowedApps": ["a"], "allowedRecordGroups": [], "allowedRecords": []},
            graph,
        )
        assert await _ids_outside_scope(context, ["in-a", "in-b"]) == ["in-b"]
        assert [s.app_ids for s in graph.check_access.await_args.kwargs["scopes"]] == [
            frozenset({"a"}), frozenset({"a"}),
        ]

    @pytest.mark.asyncio
    async def test_an_id_outside_the_users_selection_is_reported(self) -> None:
        graph = _graph(readable={"a1", "b1"}, inside={"a1"})
        context = self._context({"apps": [], "kb": [], "records": ["folder-a"]}, graph)
        assert await _ids_outside_scope(context, ["a1", "b1"]) == ["b1"]

    @pytest.mark.asyncio
    async def test_an_id_outside_the_bound_is_reported(self) -> None:
        graph = _graph(readable={"beta-root", "dup"}, inside={"beta-root"})
        outside = await _ids_outside_scope(self._context(BOUNDED, graph), ["beta-root", "dup"])
        assert outside == ["dup"]

    @pytest.mark.asyncio
    async def test_an_unknown_user_reads_nothing_under_a_bound(self) -> None:
        graph = _graph()
        graph.get_user_by_user_id = AsyncMock(return_value=None)
        assert await _ids_outside_scope(self._context(BOUNDED, graph), ["beta-root"]) == ["beta-root"]
