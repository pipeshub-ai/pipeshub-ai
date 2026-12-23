"""Unit tests for the navigate tool in knowledge_graph.py.

Uses the _make_state pattern from test_retrieval.py.
All graph provider and service calls are mocked.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.knowledge_graph import (
    KnowledgeGraph,
    _navigate_args_summary,
    _time_range_error_message,
)
from app.agents.actions.knowledge_graph.ops.scope import (
    NODE_NOT_FOUND_MESSAGE,
    SELECTION_BROWSE_HINT,
)
from app.agents.actions.knowledge_graph.ops.time_range import time_range_to_kh_filters
from app.config.constants.arangodb import Connectors, OriginTypes
from app.connectors.sources.localKB.api.knowledge_hub_models import BreadcrumbItem
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.models.entities import RecordType, Status, TicketRecord
from app.modules.agents.privacy.sources_read import sources_read_of_state
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from tests.support.record_access import InMemoryRecordAccess


def _short_id_for(state: dict, full_id: str) -> str:
    """The short "R<n>" label `RecordIdShortener` assigned `full_id` in a
    prior navigate()/lookup_record() call on this `state` — TEMPORARY
    token-savings experiment (see `RecordIdShortener` in
    `utils/chat_helpers.py`). Idempotent — returns the existing mapping."""
    shortener = state.get("record_id_shortener")
    assert shortener is not None, "record_id_shortener not set on state — call a KG tool first"
    return shortener.get_or_create_short_id(full_id)


def _grant_asked(_user_key, _org_id, node_ids=(), **_kwargs) -> AccessCheck:
    """The hub already returned these nodes, so the default graph grants them.

    A test that distinguishes permission from the conversation limit replaces
    this.
    """
    ids = frozenset(node_id for node_id in (node_ids or ()) if node_id)
    return AccessCheck(node_ids=ids, node_ids_in_scope=ids)


def _make_state(**overrides):
    """Create a ChatState-like dict with sensible defaults."""
    gp = AsyncMock()
    # Provide sensible defaults so catalog doesn't try the lazy DB fallback
    gp.get_knowledge_hub_filter_options = AsyncMock(return_value={"apps": []})
    gp.check_access = AsyncMock(side_effect=_grant_asked)
    gp.get_selection_nodes = AsyncMock(return_value={"groups": [], "records": []})
    state = {
        "org_id": "org-1",
        "user_id": "user-1",
        "graph_provider": gp,
        "logger": MagicMock(),
        "agent_knowledge": [
            {"connectorId": "conn-jira", "type": "JIRA"},
            {"connectorId": "conn-confluence", "type": "CONFLUENCE"},
        ],
        # Opt into the RecordIdShortener (disabled by default — see
        # `ChatQuery.enableRecordIdShortening`) so this suite continues to
        # exercise the shortened-id path it was written against.
        "enable_record_id_shortening": True,
    }
    state.update(overrides)
    return state


def _make_knowledge_hub_response(items=None, page=1, total=0):
    """Build a mock KnowledgeHubNodesResponse."""
    resp = MagicMock()
    resp.success = True
    resp.items = items or []
    resp.error = None
    pag = MagicMock()
    pag.page = page
    pag.limit = 20
    pag.totalItems = total
    pag.hasNext = False
    pag.hasPrev = False
    pag.totalCapped = False
    pag.nextCursor = None
    resp.pagination = pag
    return resp


def _ticket_record(id: str = "rec1") -> TicketRecord:
    """A real `TicketRecord`, as `get_record_by_id` returns — the point of the
    enrichment is the type-specific fields, so a MagicMock would assert
    nothing."""
    return TicketRecord(
        id=id,
        record_name="SaaS launch",
        record_type=RecordType.TICKET,
        external_record_id="PA-1787",
        version=1,
        origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.JIRA,
        connector_id="jira-conn",
        weburl="https://example.atlassian.net/browse/PA-1787",
        indexing_status="COMPLETED",
        status=Status.IN_PROGRESS,
        assignee="Dana",
        priority="High",
    )


def _make_node_item(id: str, name: str, node_type: str = "record", record_type: str = "TICKET",
                    has_children: bool = False, created_at: int = 0, updated_at: int = 0):
    item = MagicMock()
    item.id = id
    item.name = name
    item.nodeType = node_type
    item.recordType = record_type
    item.recordGroupType = None
    item.connector = "JIRA"
    item.hasChildren = has_children
    item.indexingStatus = "COMPLETED"
    item.sizeInBytes = None
    item.webUrl = None
    # Explicit ints (not left as auto-created MagicMocks) — `_node_item_to_row`
    # does epoch-ms arithmetic on these via `getattr(item, "createdAt", None)`,
    # which would break on an unset MagicMock attribute.
    item.createdAt = created_at
    item.updatedAt = updated_at
    return item


class TestNavigateNoKnowledge:
    @pytest.mark.asyncio
    async def test_no_knowledge_returns_error(self):
        """Empty agent_knowledge AND has_knowledge=False → error."""
        state = _make_state(agent_knowledge=[], has_knowledge=False)
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_filter_options = AsyncMock(return_value={"apps": []})
        tool = KnowledgeGraph(state=state)
        success, text = await tool.navigate()
        assert not success
        assert "No knowledge sources" in text

    @pytest.mark.asyncio
    async def test_chatbot_mode_empty_scope_uses_catalog(self):
        """Regression: navigate() must NOT error in chat mode where
        apps/kb/agent_knowledge are empty but has_knowledge=True."""
        state = {
            "org_id": "org-1",
            "user_id": "user-1",
            "has_knowledge": True,
            "available_connectors": [
                {"id": "conn-jira", "name": "Jira Cloud", "type": "JIRA"},
            ],
            "graph_provider": AsyncMock(),
        }
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value=None)
        gp.get_knowledge_hub_filter_options = AsyncMock(return_value={"apps": []})

        item = _make_node_item("app1", "Jira", node_type="app")
        mock_resp = _make_knowledge_hub_response(items=[item], total=1)

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            tool = KnowledgeGraph(state=state)
            success, text = await tool.navigate()

        assert success


class TestNavigateNoState:
    @pytest.mark.asyncio
    async def test_no_state_returns_error(self):
        tool = KnowledgeGraph(state=None)
        success, text = await tool.navigate()
        assert not success


class TestNavigateNoGraphProvider:
    @pytest.mark.asyncio
    async def test_no_provider_returns_error(self):
        state = _make_state(graph_provider=None)
        tool = KnowledgeGraph(state=state)
        success, text = await tool.navigate()
        assert not success
        assert "Graph provider" in text


class TestNavigateRoot:
    @pytest.mark.asyncio
    async def test_root_returns_apps(self):
        state = _make_state()
        graph_provider = state["graph_provider"]
        graph_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        graph_provider.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
        graph_provider.get_knowledge_hub_node_access = AsyncMock(return_value=None)

        item = _make_node_item("app1", "Jira", node_type="app")
        mock_resp = _make_knowledge_hub_response(items=[item], total=1)

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            tool = KnowledgeGraph(state=state)
            success, text = await tool.navigate()

        assert success
        assert "app1" in text or "Jira" in text


class TestTheRootInATurnOthersRead:
    """Listing the root names only the sources the run's prompts name; the rest are counted."""

    @pytest.mark.asyncio
    async def test_a_source_it_may_not_name_is_left_out_and_counted(self) -> None:
        from app.modules.agents.context.named_sources import (
            NAMED_SOURCES_KEY,
            NamedSources,
        )

        state = _make_state(**{NAMED_SOURCES_KEY: NamedSources(knowledge=({"connectorId": "app-board"},), limited=True)})
        graph_provider = state["graph_provider"]
        graph_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        graph_provider.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
        graph_provider.get_knowledge_hub_node_access = AsyncMock(return_value=None)
        items = [
            _make_node_item("app-board", "Bluebird board", node_type="app"),
            _make_node_item("app-private", "Dana private notes", node_type="app"),
        ]

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=_make_knowledge_hub_response(items=items, total=2)),
        ):
            success, text = await KnowledgeGraph(state=state).navigate()

        assert success
        assert "Bluebird board" in text
        assert "Dana private notes" not in text and "app-private" not in text
        assert "1 other source not listed" in text


class TestNavigateIssueKeyUnderASelection:
    """The same key can exist on more than one connector. The copy inside the
    conversation is the one navigate opens."""

    @staticmethod
    def _match(record_id: str, name: str, connector: str) -> MagicMock:
        match = MagicMock()
        match.id = record_id
        match.name = name
        match.connector_name = connector
        return match

    @pytest.mark.asyncio
    async def test_an_in_scope_copy_is_opened_ahead_of_another_connectors(self) -> None:
        state = _make_state()
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value={
            "id": "stub-pp1", "name": "PP-1 Launch", "nodeType": "record",
            "subType": "TICKET", "connector": "JIRA",
        })
        gp.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
        gp.get_linked_records = AsyncMock(return_value=[])
        mock_resp = _make_knowledge_hub_response(items=[], total=0)
        mock_resp.breadcrumbs = []
        resolver = MagicMock()
        resolver.resolve_many = AsyncMock(return_value=MagicMock(matches=[
            self._match("other-pp1", "PP-1 elsewhere", "Jira-all-spaces"),
            self._match("stub-pp1", "PP-1 Launch", "Jira"),
        ]))
        get_nodes = AsyncMock(return_value=mock_resp)
        with patch(
            "app.agents.actions.knowledge_graph.knowledge_graph.RecordResolver",
            return_value=resolver,
        ), patch(
            "app.agents.actions.knowledge_graph.knowledge_graph.ids_within_scope",
            new=AsyncMock(return_value={"stub-pp1"}),
        ), patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=get_nodes,
        ):
            success, text = await KnowledgeGraph(state=state).navigate(node_id="PP-1")

        assert success
        assert get_nodes.await_args.kwargs["parent_id"] == "stub-pp1"
        assert "PP-1 Launch" in text

    @pytest.mark.asyncio
    async def test_an_out_of_scope_key_names_the_other_copy_and_succeeds(self) -> None:
        state = _make_state()
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        resolver = MagicMock()
        resolver.resolve_many = AsyncMock(return_value=MagicMock(matches=[
            self._match("other-pp1", "PP-1 elsewhere", "Jira-all-spaces"),
        ]))
        get_nodes = AsyncMock()
        with patch(
            "app.agents.actions.knowledge_graph.knowledge_graph.RecordResolver",
            return_value=resolver,
        ), patch(
            "app.agents.actions.knowledge_graph.knowledge_graph.ids_within_scope",
            new=AsyncMock(return_value=set()),
        ), patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=get_nodes,
        ):
            success, text = await KnowledgeGraph(state=state).navigate(node_id="PP-1")

        assert success
        assert "Jira-all-spaces" in text
        assert "outside" in text
        get_nodes.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_issue_key_that_matches_nothing_points_to_a_search(self) -> None:
        state = _make_state()
        state["graph_provider"].get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        resolver = MagicMock()
        resolver.resolve_many = AsyncMock(return_value=MagicMock(matches=[]))
        get_nodes = AsyncMock()
        with patch(
            "app.agents.actions.knowledge_graph.knowledge_graph.RecordResolver", return_value=resolver,
        ), patch("app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes", new=get_nodes):
            success, text = await KnowledgeGraph(state=state).navigate(node_id="PP-404")

        assert not success
        assert "PP-404" in text and "knowledgegraph__search" in text and "lookup_record" not in text
        get_nodes.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_folder_selection_does_not_narrow_children_to_other_connectors(self) -> None:
        state = _make_state(
            has_knowledge=True,
            filters={
                "apps": [], "kb": [], "recordGroups": [],
                "records": ["folder-1"], "recordsExact": [],
            },
            available_connectors=[{"id": "conn-demo", "name": "Demo", "type": "DEMO"}],
        )
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value={
            "id": "folder-1", "name": "Report One", "nodeType": "record",
            "subType": "FILE", "connector": "KB",
        })
        gp.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
        gp.get_linked_records = AsyncMock(return_value=[])
        child = _make_node_item("file-1", "alpha-north-revenue", "record", "FILE")
        mock_resp = _make_knowledge_hub_response(items=[child], total=1)
        mock_resp.breadcrumbs = []
        get_nodes = AsyncMock(return_value=mock_resp)
        with patch(
            "app.agents.actions.knowledge_graph.knowledge_graph.selection_browse_refusal",
            new=AsyncMock(return_value=None),
        ), patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=get_nodes,
        ):
            success, text = await KnowledgeGraph(state=state).navigate(node_id="folder-1")

        assert success
        assert get_nodes.await_args.kwargs["connector_ids"] in (None, [])
        assert "alpha-north-revenue" in text

    @pytest.mark.asyncio
    async def test_without_a_node_a_selection_points_at_its_listing_and_a_search_in_it(self) -> None:
        state = _make_state(
            has_knowledge=True,
            filters={"apps": [], "kb": [], "records": ["folder-1"], "selectionApps": ["conn-jira"]},
        )
        state["graph_provider"].get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        get_nodes = AsyncMock()
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes", new=get_nodes,
        ):
            success, text = await KnowledgeGraph(state=state).navigate()

        assert not success and text == SELECTION_BROWSE_HINT
        assert "source_ids=[<id>]" in text
        get_nodes.assert_not_called()


class TestNavigateStaysInsideTheLimit:
    """A conversation limited to one group must not be shown what is above it,
    or a child the user cannot read."""

    APP = "app-snow"
    PARENT = "it-parent"
    SELECTED = "it-child"
    ANDROID = "android"
    SIBLING = "hr-category"
    SECRET = "secret-article"
    WIKI = "wiki-outside"
    TICKET = "ticket-inside"
    READABLE = {APP, PARENT, SELECTED, ANDROID, SIBLING, WIKI, TICKET}
    NAMES = {
        APP: "Servicenow", PARENT: "IT parent", SELECTED: "IT",
        ANDROID: "Android", SIBLING: "HR", SECRET: "Secret article",
        WIKI: "Wiki page", TICKET: "In-scope ticket",
    }

    def _rows(self) -> dict:
        return {
            self.APP: {"id": self.APP, "connectorId": self.APP, "groupIds": []},
            self.PARENT: {"id": self.PARENT, "connectorId": self.APP, "groupIds": [self.PARENT]},
            self.SELECTED: {"id": self.SELECTED, "connectorId": self.APP, "groupIds": [self.SELECTED]},
            self.ANDROID: {"id": self.ANDROID, "connectorId": self.APP, "groupIds": [self.SELECTED]},
            self.SIBLING: {"id": self.SIBLING, "connectorId": self.APP, "groupIds": [self.PARENT]},
            self.SECRET: {"id": self.SECRET, "connectorId": self.APP, "groupIds": [self.SELECTED]},
            self.WIKI: {"id": self.WIKI, "connectorId": "other-app", "groupIds": ["other"]},
            self.TICKET: {"id": self.TICKET, "connectorId": self.APP, "groupIds": [self.SELECTED]},
        }

    def _state(self, filters) -> dict:
        from app.modules.retrieval import selection_scope
        from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

        selection_scope._memo.clear()
        rows = self._rows()

        async def accessible(_user_key, _org_id, node_ids, _virtual_record_ids, **_kwargs) -> list:
            return [rows[node_id] for node_id in node_ids if node_id in self.READABLE]

        async def selection_nodes(_org_id, group_ids=(), record_ids=(), exact_record_ids=(), limit=200) -> dict:
            groups, records = [], []
            if self.SELECTED in group_ids:
                groups.append({"id": self.SELECTED, "connectorId": self.APP})
                records.extend(
                    {"id": node_id, "vrid": node_id, "connectorId": self.APP}
                    for node_id in (self.ANDROID, self.SECRET, self.TICKET)
                )
            return {"groups": groups, "records": records}

        fake = MagicMock()
        fake.logger = MagicMock()
        fake._kh_v3_accessible_rows = accessible
        state = _make_state(
            has_knowledge=True,
            filters=filters,
            agent_knowledge=[{"connectorId": self.APP, "name": "Servicenow", "type": "SERVICENOW"}],
        )
        gp = state["graph_provider"]
        gp.check_access = lambda *args, **kwargs: IGraphDBProvider.check_access(fake, *args, **kwargs)
        gp.get_selection_nodes = selection_nodes
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key"})
        gp.get_linked_records = AsyncMock(return_value=[])
        gp.get_record_by_id = AsyncMock(return_value=None)

        async def node_access(node_id, **_kwargs) -> dict | None:
            if node_id not in self.READABLE:
                return None
            if node_id == self.APP:
                kind = "app"
            elif node_id in (self.ANDROID, self.SECRET, self.WIKI, self.TICKET):
                kind = "record"
            else:
                kind = "recordGroup"
            return {
                "id": node_id, "name": self.NAMES[node_id], "nodeType": kind,
                "subType": None, "connector": "SERVICENOW",
            }

        gp.get_knowledge_hub_node_access = AsyncMock(side_effect=node_access)
        return state

    def _response(self, items, crumbs) -> MagicMock:
        resp = _make_knowledge_hub_response(items=items, total=len(items))
        resp.typed_records = None
        resp.breadcrumbs = [
            BreadcrumbItem(
                id=node_id,
                name=self.NAMES[node_id],
                nodeType="app" if node_id == self.APP else "recordGroup",
                subType=None,
            )
            for node_id in crumbs
        ]
        return resp

    async def _open(self, filters, node_id, items, crumbs, linked=None) -> tuple:
        state = self._state(filters)
        if linked is not None:
            state["graph_provider"].get_linked_records = AsyncMock(return_value=linked)
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=self._response(items, crumbs)),
        ):
            return await KnowledgeGraph(state=state).navigate(node_id=node_id)

    @pytest.mark.asyncio
    async def test_the_path_stops_at_the_selected_group_and_unreadable_children_are_omitted(self) -> None:
        filters = {
            "apps": [], "kb": [], "recordGroups": [self.SELECTED],
            "records": [], "recordsExact": [],
        }
        success, text = await self._open(
            filters, self.SELECTED,
            [
                _make_node_item(self.ANDROID, self.NAMES[self.ANDROID], "recordGroup", "KB"),
                _make_node_item(self.SIBLING, self.NAMES[self.SIBLING], "recordGroup", "KB"),
                _make_node_item(self.SECRET, self.NAMES[self.SECRET], "record", "FILE"),
            ],
            [self.APP, self.PARENT, self.SELECTED],
        )
        assert success
        assert self.NAMES[self.ANDROID] in text
        assert self.NAMES[self.PARENT] not in text
        assert self.NAMES[self.APP] not in text
        assert self.NAMES[self.SIBLING] not in text
        assert self.NAMES[self.SECRET] not in text
        assert "to see siblings" not in text
        assert "fetch_record" not in text

    @pytest.mark.asyncio
    async def test_a_child_of_the_selection_names_the_selected_group_and_not_its_parent(self) -> None:
        filters = {
            "apps": [], "kb": [], "recordGroups": [self.SELECTED],
            "records": [], "recordsExact": [],
        }
        success, text = await self._open(
            filters, self.ANDROID, [],
            [self.APP, self.PARENT, self.SELECTED, self.ANDROID],
            linked=[
                {"id": self.WIKI, "name": self.NAMES[self.WIKI], "recordType": "PAGE", "relationshipType": "LINKED_TO"},
                {"id": self.TICKET, "name": self.NAMES[self.TICKET], "recordType": "FILE", "relationshipType": "LINKED_TO"},
                {"id": self.SECRET, "name": self.NAMES[self.SECRET], "recordType": "FILE", "relationshipType": "LINKED_TO"},
            ],
        )
        assert success
        assert self.NAMES[self.SELECTED] in text
        assert self.NAMES[self.PARENT] not in text
        assert self.NAMES[self.APP] not in text
        assert "to see siblings" in text
        assert self.NAMES[self.TICKET] in text
        assert self.NAMES[self.WIKI] not in text
        assert self.NAMES[self.SECRET] not in text

    @pytest.mark.asyncio
    async def test_without_a_limit_an_unreadable_child_is_omitted_and_the_path_stays(self) -> None:
        from app.services.graph_db.interface.graph_db_provider import AccessCheck

        state = _make_state(has_knowledge=True, filters={})
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value={
            "id": "folder", "name": "Folder", "nodeType": "recordGroup", "connector": "KB",
        })

        def check_access(_user_key, _org_id, node_ids=(), **_kwargs) -> AccessCheck:
            ids = frozenset(node_id for node_id in node_ids if node_id != self.SECRET)
            return AccessCheck(node_ids=ids, node_ids_in_scope=ids)

        gp.check_access = AsyncMock(side_effect=check_access)
        resp = _make_knowledge_hub_response(items=[
            _make_node_item(self.ANDROID, self.NAMES[self.ANDROID], "record", "FILE"),
            _make_node_item(self.SECRET, self.NAMES[self.SECRET], "record", "FILE"),
        ], total=2)
        resp.typed_records = None
        resp.breadcrumbs = [
            BreadcrumbItem(id=self.APP, name=self.NAMES[self.APP], nodeType="app", subType=None),
        ]
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=resp),
        ):
            success, text = await KnowledgeGraph(state=state).navigate(node_id="folder")
        assert success
        assert self.NAMES[self.APP] in text
        assert self.NAMES[self.ANDROID] in text
        assert self.NAMES[self.SECRET] not in text


class TestNavigateDeniedNode:
    @pytest.mark.asyncio
    async def test_denied_node_returns_empty(self):
        state = _make_state()
        graph_provider = state["graph_provider"]
        graph_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        # Node access denied → None
        graph_provider.get_knowledge_hub_node_access = AsyncMock(return_value=None)

        mock_resp = _make_knowledge_hub_response(items=[], total=0)
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            tool = KnowledgeGraph(state=state)
            success, text = await tool.navigate(node_id="denied-node")

        # Denied and missing must produce identical output
        assert (success, text) == (False, NODE_NOT_FOUND_MESSAGE)


class TestNavigateMissingNode:
    @pytest.mark.asyncio
    async def test_missing_node_same_as_denied(self):
        state = _make_state()
        graph_provider = state["graph_provider"]
        graph_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        # Missing node → None (same code path as denied)
        graph_provider.get_knowledge_hub_node_access = AsyncMock(return_value=None)

        mock_resp = _make_knowledge_hub_response(items=[], total=0)
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            tool = KnowledgeGraph(state=state)
            success, text = await tool.navigate(node_id="does-not-exist")

        assert (success, text) == (False, NODE_NOT_FOUND_MESSAGE)

    @pytest.mark.asyncio
    async def test_a_name_passed_as_node_id_is_told_what_node_id_takes(self) -> None:
        state = _make_state()
        state["graph_provider"].get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        state["graph_provider"].get_knowledge_hub_node_access = AsyncMock(return_value=None)
        get_nodes = AsyncMock()
        with patch("app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes", new=get_nodes):
            success, text = await KnowledgeGraph(state=state).navigate(node_id="Launch SaaS")

        assert not success
        assert "not a name" in text and "knowledgegraph__list_files(query=...)" in text
        assert "outside" not in text and "no items at root" not in text
        get_nodes.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_node_in_a_switched_off_demo_app_reads_as_missing(self) -> None:
        state = _make_state()
        state["graph_provider"].get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        state["graph_provider"].get_knowledge_hub_node_access = AsyncMock(
            return_value={"nodeType": "record", "name": "Demo"},
        )
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService._belongs_to",
            new=AsyncMock(return_value=True),
        ):
            success, text = await KnowledgeGraph(state=state).navigate(node_id="demo-node")

        assert (success, text) == (False, NODE_NOT_FOUND_MESSAGE)

    @pytest.mark.asyncio
    async def test_the_root_listing_is_unchanged_without_a_node_id(self) -> None:
        state = _make_state()
        state["graph_provider"].get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=_make_knowledge_hub_response(items=[], total=0)),
        ):
            success, text = await KnowledgeGraph(state=state).navigate()

        assert success and "no items at root" in text


class TestNavigateRecordWithChildren:
    @pytest.mark.asyncio
    async def test_record_node_shows_children_and_related(self):
        state = _make_state()
        graph_provider = state["graph_provider"]
        graph_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        graph_provider.get_knowledge_hub_node_access = AsyncMock(return_value={
            "id": "rec1",
            "name": "PA-1787 Payment outage",
            "nodeType": "record",
            "subType": "TICKET",
            "connector": "JIRA",
            "webUrl": "https://example.atlassian.net/browse/PA-1787",
            "indexingStatus": "COMPLETED",
        })
        graph_provider.get_knowledge_hub_breadcrumbs = AsyncMock(side_effect=AssertionError(
            "the raw hierarchy names ancestors the user cannot open"))
        graph_provider.get_linked_records = AsyncMock(return_value=[
            {
                "id": "rel1",
                "name": "Agent Loop Doc",
                "recordType": "CONFLUENCE_PAGE",
                "connectorName": "CONFLUENCE",
                "webUrl": "https://example.atlassian.net/wiki/spaces/ENG/pages/123",
                "relationshipType": "LINKED_TO",
                "hasChildren": False,
                "indexingStatus": "COMPLETED",
            }
        ])

        child_item = _make_node_item("child1", "PA-1801 Fix retry", "record", "TICKET", has_children=True)
        mock_resp = _make_knowledge_hub_response(items=[child_item], total=1)
        mock_resp.breadcrumbs = [
            BreadcrumbItem(id="app1", name="Jira", nodeType="app", subType="JIRA"),
            BreadcrumbItem(id="rg1", name="Payments", nodeType="recordGroup", subType="PROJECT"),
            BreadcrumbItem(id="rec1", name="PA-1787 Payment outage", nodeType="record", subType="TICKET"),
        ]
        get_nodes = AsyncMock(return_value=mock_resp)

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=get_nodes,
        ):
            tool = KnowledgeGraph(state=state)
            success, text = await tool.navigate(node_id="rec1")
        # The placement trail the listing computes for this user.
        assert get_nodes.await_args.kwargs["include"] == ["breadcrumbs"]

        assert success
        assert f"Record ID: {_short_id_for(state, 'rec1')}" in text
        assert "PA-1787" in text
        assert "Jira" in text or "Payments" in text  # breadcrumbs
        assert f"record_id={_short_id_for(state, 'child1')}" in text
        assert "Related:" in text
        assert f"record_id={_short_id_for(state, 'rel1')}" in text

    @pytest.mark.asyncio
    async def test_a_linked_record_outside_the_agents_sources_is_not_named(self) -> None:
        from app.services.graph_db.interface.graph_db_provider import AccessCheck

        state = _make_state(filters={
            "apps": ["conn-jira"], "kb": [],
            "allowedApps": ["conn-jira"], "allowedRecordGroups": [], "allowedRecords": [],
        })
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value={
            "id": "rec1", "name": "PA-1787", "nodeType": "record", "subType": "TICKET", "connector": "JIRA",
        })
        gp.get_linked_records = AsyncMock(return_value=[
            {"id": "in-jira", "name": "Jira twin", "recordType": "TICKET", "relationshipType": "LINKED_TO"},
            {"id": "in-wiki", "name": "Wiki page", "recordType": "CONFLUENCE_PAGE", "relationshipType": "LINKED_TO"},
        ])
        gp.check_access = AsyncMock(side_effect=lambda key, org, node_ids=(), scopes=(), **_: AccessCheck(
            node_ids=frozenset(node_ids), node_ids_in_scope=frozenset(node_ids) & {"rec1", "in-jira"},
        ))
        mock_resp = _make_knowledge_hub_response(items=[], total=0)
        mock_resp.breadcrumbs = []
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            success, text = await KnowledgeGraph(state=state).navigate(node_id="rec1")

        assert success
        assert "Jira twin" in text and "Wiki page" not in text

    @staticmethod
    async def _navigate_with_linked_failure(error: Exception) -> tuple[bool, str]:
        state = _make_state()
        graph_provider = state["graph_provider"]
        graph_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        graph_provider.get_knowledge_hub_node_access = AsyncMock(return_value={
            "id": "rec1", "name": "PA-1787 Payment outage", "nodeType": "record", "subType": "TICKET",
        })
        graph_provider.get_linked_records = AsyncMock(side_effect=error)
        child_item = _make_node_item("child1", "PA-1801 Fix retry", "record", "TICKET")
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=_make_knowledge_hub_response(items=[child_item], total=1)),
        ):
            return await KnowledgeGraph(state=state).navigate(node_id="rec1")

    @pytest.mark.asyncio
    async def test_unverifiable_linked_record_access_fails_the_call(self) -> None:
        success, text = await self._navigate_with_linked_failure(
            PermissionVerificationUnavailableError("graph down")
        )
        assert not success
        assert "PA-1801" not in text

    @pytest.mark.asyncio
    async def test_other_linked_record_failures_degrade_to_no_related(self) -> None:
        success, text = await self._navigate_with_linked_failure(RuntimeError("boom"))
        assert success
        assert "PA-1801" in text
        assert "Related:" not in text


class TestPlaceholdersInAView:
    @pytest.mark.asyncio
    async def test_a_placeholder_is_shown_without_its_name_and_is_not_among_what_was_read(self) -> None:
        """Nobody can open it, so counting it would hide the answer from every reader. It can still be browsed through."""
        state = _make_state(enable_record_id_shortening=False)
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value={
            "id": "rec1", "name": "Open page", "nodeType": "record", "subType": "TICKET", "connector": "JIRA",
        })
        gp.get_linked_records = AsyncMock(return_value=[
            {"id": "stub-link", "name": "Secret link", "recordType": "TICKET", "webUrl": "https://x.test/secret-link"},
        ])
        stubs = frozenset({"stub-dir", "stub-link", "stub-row"})
        gp.check_access = AsyncMock(side_effect=lambda _k, _o, node_ids=(), **_: AccessCheck(
            node_ids=frozenset(node_ids), node_ids_in_scope=frozenset(node_ids), placeholder_ids=stubs & set(node_ids),
        ))
        stub_row = _make_node_item("stub-row", "Secret row", has_children=True)
        stub_row.isPlaceholder = True
        stub_row.webUrl = "https://x.test/secret-row"
        resp = _make_knowledge_hub_response(items=[_make_node_item("child1", "Child"), stub_row], total=2)
        resp.typed_records = None
        resp.breadcrumbs = [BreadcrumbItem(id="stub-dir", name="Secret folder", nodeType="record", subType=None)]
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes", new=AsyncMock(return_value=resp),
        ):
            success, text = await KnowledgeGraph(state=state).navigate(node_id="rec1")

        assert success
        assert "secret" not in text.lower()
        assert text.count("(not synced)") == 3 and "record_id=stub-row" in text
        assert state["known_record_ids"] == {"rec1", "child1"}
        assert not stubs & set(sources_read_of_state(state)["recordIds"])


class TestNavigateExposesRecordMetadata:
    """`get_knowledge_hub_node_access` returns identity and indexing state
    only, so opening a ticket used to show no status, assignee or priority —
    the fields a question about that ticket usually turns on. The navigator
    loads the typed Record for the current node and renders its
    `to_llm_context()` block instead."""

    def _state_on_ticket(self, record):
        state = _make_state()
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value={
            "id": "rec1",
            "name": "SaaS launch",
            "nodeType": "record",
            "subType": "TICKET",
            "connector": "JIRA",
            "webUrl": "https://example.atlassian.net/browse/PA-1787",
            "indexingStatus": "COMPLETED",
        })
        gp.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
        gp.get_linked_records = AsyncMock(return_value=[])
        gp.get_record_by_id = AsyncMock(return_value=record)
        return state

    async def _navigate(self, state, node_id="rec1", **kwargs):
        mock_resp = _make_knowledge_hub_response(
            items=[_make_node_item("child1", "PA-1801 Fix retry")], total=1,
        )
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            return await KnowledgeGraph(state=state).navigate(node_id=node_id, **kwargs)

    @pytest.mark.asyncio
    async def test_ticket_status_and_assignee_are_shown(self):
        state = self._state_on_ticket(_ticket_record())

        success, text = await self._navigate(state)

        assert success
        assert "* Status: IN_PROGRESS" in text
        assert "* Priority: High" in text
        assert "* Assignee: Dana" in text
        assert "External ID: PA-1787" in text

    @pytest.mark.asyncio
    async def test_pull_request_merge_state_is_shown(self):
        """A PR node used to show only the base header, so the model guessed
        whether it was merged."""
        from app.models.entities import PullRequestRecord
        pr = PullRequestRecord(
            id="rec1",
            record_name="Fix login redirect",
            record_type=RecordType.PULL_REQUEST,
            external_record_id="123/pull/42",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.GITHUB,
            connector_id="gh-conn",
            weburl="https://github.com/org/repo/pull/42",
            status="DONE",
            creator_name="octocat",
            merged_by="hubot",
        )
        state = self._state_on_ticket(pr)

        success, text = await self._navigate(state)

        assert success
        assert "* Status: Merged" in text
        assert "* Author: octocat" in text
        assert "* Merged By: hubot" in text

    @pytest.mark.asyncio
    async def test_read_step_is_offered_for_a_record_node(self):
        state = self._state_on_ticket(_ticket_record())

        _success, text = await self._navigate(state)

        # The navigated record AND the children it just listed: a listing hands
        # back ids and metadata and nothing the children say, so a hint naming
        # only `rec1` left the model walking the tree without ever reading it.
        rec_id = _short_id_for(state, "rec1")
        child_id = _short_id_for(state, "child1")
        assert f'knowledgegraph__fetch_record(record_ids=["{rec_id}", "{child_id}"])' in text

    @pytest.mark.asyncio
    async def test_read_step_is_not_offered_for_a_non_record_node(self):
        """Regression: the fetch hint used to be printed for every node,
        including apps and recordGroups, whose ids cannot be fetched."""
        state = _make_state()
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value={
            "id": "rg1", "name": "Payments", "nodeType": "recordGroup",
            "subType": "PROJECT", "connector": "JIRA",
            "webUrl": None, "indexingStatus": None,
        })
        gp.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])

        _success, text = await self._navigate(state, node_id="rg1")

        rg_id = _short_id_for(state, "rg1")
        child_id = _short_id_for(state, "child1")
        assert f"Node ID: {rg_id}" in text
        # Its record children are readable and are offered; the recordGroup's
        # own id must never reach a fetch call.
        assert f'knowledgegraph__fetch_record(record_ids=["{child_id}"])' in text
        assert rg_id not in text.split("Next:")[-1]

    @pytest.mark.asyncio
    async def test_metadata_load_failure_does_not_break_navigation(self):
        state = self._state_on_ticket(None)
        state["graph_provider"].get_record_by_id = AsyncMock(side_effect=RuntimeError("arango down"))

        success, text = await self._navigate(state)

        assert success
        assert f"Record ID: {_short_id_for(state, 'rec1')}" in text
        assert f"record_id={_short_id_for(state, 'child1')}" in text

    @pytest.mark.asyncio
    async def test_later_pages_skip_the_extra_record_read(self):
        state = self._state_on_ticket(_ticket_record())

        await self._navigate(state, page=2)

        state["graph_provider"].get_record_by_id.assert_not_awaited()


class TestNavigateRemembersRecordIds:
    """Reporting the IDs is what makes `knowledgegraph__fetch_record` available
    for them — see `hooks/citations.py`."""

    @pytest.mark.asyncio
    async def test_current_and_child_record_ids_are_remembered(self):
        state = _make_state()
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value={
            "id": "rec1", "name": "Epic", "nodeType": "record", "subType": "TICKET",
            "connector": "JIRA", "webUrl": None, "indexingStatus": "COMPLETED",
        })
        gp.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
        gp.get_linked_records = AsyncMock(return_value=[])
        gp.get_record_by_id = AsyncMock(return_value=None)

        mock_resp = _make_knowledge_hub_response(
            items=[_make_node_item("child1", "Story A")], total=1,
        )
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            await KnowledgeGraph(state=state).navigate(node_id="rec1")

        assert state["known_record_ids"] == {"rec1", "child1"}

    @pytest.mark.asyncio
    async def test_rows_cut_by_the_byte_cap_never_reach_a_recovery_reply(self) -> None:
        """The fetch reply for an unknown id lists remembered records; a row the
        25KB cap cut was never shown, so it must not be listed there."""
        from types import SimpleNamespace

        from app.agents.actions.knowledge_graph.ops.fetch import execute_fetch_record

        state = _make_state(enable_record_id_shortening=False)
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value={
            "id": "rec1", "name": "Epic", "nodeType": "record", "subType": "TICKET",
            "connector": "JIRA", "webUrl": None, "indexingStatus": "COMPLETED",
        })
        gp.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
        gp.get_linked_records = AsyncMock(return_value=[])
        gp.get_record_by_id = AsyncMock(return_value=None)
        InMemoryRecordAccess().serve(gp)
        unknown = "deadbeef-0000-4000-8000-000000000000"

        def check_access(_user_key, _org_id, node_ids=(), **_kwargs) -> AccessCheck:
            ids = frozenset(node_id for node_id in (node_ids or ()) if node_id != unknown)
            return AccessCheck(node_ids=ids, node_ids_in_scope=ids)

        gp.check_access = AsyncMock(side_effect=check_access)
        children = []
        for i in range(200):
            item = _make_node_item(f"{i:08x}-1111-4222-8333-944445555666", f"Story {i}")
            item.webUrl = "https://example.atlassian.net/browse/" + "x" * 300
            children.append(item)
        mock_resp = _make_knowledge_hub_response(items=children, total=200)
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            ok, text = await KnowledgeGraph(state=state).navigate(node_id="rec1", limit=200)

        cut = [c.id for c in children if c.id not in text]
        assert ok is True and cut, "the listing must be long enough to be cut"
        assert not set(cut) & state["known_record_ids"]

        context = SimpleNamespace(
            org_id="org-1", user_id="user-1", graph_provider=gp, full_records_fetched=set(),
            tool_state=state, is_multimodal_llm=False, context_length=128_000, query="",
            retrieval_service=None,
        )
        output, _ = await execute_fetch_record(
            context=context, virtual_records={}, citation_ref_mapper=None,
            record_ids=[unknown],
        )
        assert "Records returned earlier in this conversation:" in output.error
        assert not [rid for rid in cut if rid in output.error]

    @pytest.mark.asyncio
    async def test_the_viewed_record_stays_listed_on_a_full_page(self) -> None:
        """The header and the read hint name the viewed record first; a full
        50-row page must not push it out of the 20 the recovery reply lists."""
        import re
        from types import SimpleNamespace

        from app.agents.actions.knowledge_graph.ops.fetch import execute_fetch_record

        current = "8a2cfb7d-04fc-4647-a5db-4602ab67b1f0"
        state = _make_state(enable_record_id_shortening=False)
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value={
            "id": current, "name": "Call notes", "nodeType": "record", "subType": "TICKET",
            "connector": "JIRA", "webUrl": None, "indexingStatus": "COMPLETED",
        })
        gp.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
        gp.get_linked_records = AsyncMock(return_value=[
            {"id": f"{i:08x}-2222-4222-8333-944445555666", "name": f"Linked {i}"} for i in range(5)
        ])
        gp.get_record_by_id = AsyncMock(return_value=None)
        InMemoryRecordAccess().serve(gp)
        unknown = "8a2cfb7d-04fc-4647-8d43-5d0527800009"

        def check_access(_user_key, _org_id, node_ids=(), **_kwargs) -> AccessCheck:
            ids = frozenset(node_id for node_id in (node_ids or ()) if node_id != unknown)
            return AccessCheck(node_ids=ids, node_ids_in_scope=ids)

        gp.check_access = AsyncMock(side_effect=check_access)
        children = [
            _make_node_item(f"{i:08x}-1111-4222-8333-944445555666", f"Story {i}") for i in range(50)
        ]
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=_make_knowledge_hub_response(items=children, total=50)),
        ):
            ok, text = await KnowledgeGraph(state=state).navigate(node_id=current)

        context = SimpleNamespace(
            org_id="org-1", user_id="user-1", graph_provider=gp, full_records_fetched=set(),
            tool_state=state, is_multimodal_llm=False, context_length=128_000, query="",
            retrieval_service=None,
        )
        output, _ = await execute_fetch_record(
            context=context, virtual_records={}, citation_ref_mapper=None,
            record_ids=[unknown],
        )

        bullets = [line[2:].split(" ")[0] for line in output.error.splitlines() if line.startswith("- ")]
        hinted = re.findall(r'"([0-9a-f-]{36})"', text.split("knowledgegraph__fetch_record(", 1)[1].split(")")[0])
        assert ok is True and current in bullets
        assert hinted and set(hinted) <= set(bullets)
        assert f"The closest to the id you used is {current} (Call notes)." in output.error

    @pytest.mark.asyncio
    async def test_container_node_ids_are_not_remembered(self):
        """An app or recordGroup id is not fetchable, so offering it as one
        would only produce a failed call."""
        state = _make_state()
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value=None)
        gp.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])

        mock_resp = _make_knowledge_hub_response(
            items=[_make_node_item("app1", "Jira", node_type="app", record_type=None)],
            total=1,
        )
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            await KnowledgeGraph(state=state).navigate()

        assert not state.get("known_record_ids")


class TestNavigateAgentScoping:
    @pytest.mark.asyncio
    async def test_agent_scoping_applied(self):
        """connector_ids from agent_knowledge are passed to get_nodes."""
        state = _make_state()
        graph_provider = state["graph_provider"]
        graph_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        graph_provider.get_knowledge_hub_node_access = AsyncMock(return_value=None)
        graph_provider.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])

        captured = {}
        mock_resp = _make_knowledge_hub_response(items=[], total=0)

        async def capture_get_nodes(self_inner, **kwargs):
            captured.update(kwargs)
            return mock_resp

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=capture_get_nodes,
        ):
            tool = KnowledgeGraph(state=state)
            await tool.navigate()

        assert captured["connector_ids"] == ["conn-jira", "conn-confluence"]
        assert captured["record_group_ids"] is None

    @staticmethod
    async def _navigate_filters(state: dict, node_id: str | None = None, node_info: dict | None = None) -> dict:
        """The filters navigate hands the listing service for ``node_id``."""
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value=node_info)
        gp.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
        captured = {}

        async def capture_get_nodes(self_inner: object, **kwargs: object) -> MagicMock:
            captured.update(kwargs)
            return _make_knowledge_hub_response(items=[], total=0)

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=capture_get_nodes,
        ):
            await KnowledgeGraph(state=state).navigate(node_id=node_id)
        return captured

    @pytest.mark.asyncio
    async def test_knowledge_base_is_a_connector_filter(self) -> None:
        """A KB is an app: its records carry its id as connectorId. Sent as a
        record group, the connector filter of the other apps hid every child."""
        state = _make_state(
            agent_knowledge=[
                {"connectorId": "conn-jira", "type": "JIRA"},
                {"connectorId": "kb-a", "type": "KB"},
            ],
        )
        captured = await self._navigate_filters(state, node_id="kb-a")
        assert captured["parent_id"] == "kb-a"
        assert captured["connector_ids"] == ["conn-jira", "kb-a"]
        assert captured["record_group_ids"] is None

    @pytest.mark.asyncio
    async def test_kb_only_agent_stays_inside_its_kb(self) -> None:
        """Opening another app filters by the agent's KB, so the service
        returns none of that app's children; no catalog-wide fallback."""
        state = _make_state(
            agent_knowledge=[{"connectorId": "kb-a", "type": "KB"}],
            available_connectors=[{"id": "conn-other", "name": "Other", "type": "JIRA"}],
            has_knowledge=True,
        )
        captured = await self._navigate_filters(
            state, node_id="conn-other", node_info={"nodeType": "app", "name": "Other"},
        )
        assert captured["connector_ids"] == ["kb-a"]

    @pytest.mark.asyncio
    async def test_attachment_in_kb_is_not_a_connector_filter(self) -> None:
        """A chat-mode turn puts its attachments' virtual record ids in kb;
        they are not apps, so they never become a connector filter."""
        state = _make_state(
            agent_knowledge=[],
            kb=["kb-a", "vrid-1"],
            attachment_record_ids=["vrid-1"],
            has_knowledge=True,
        )
        captured = await self._navigate_filters(state, node_id="kb-a")
        assert captured["connector_ids"] == ["kb-a"]

    @pytest.mark.asyncio
    async def test_nothing_picked_opens_a_kb_by_the_users_access(self) -> None:
        """The connector catalog leaves knowledge bases out: used as the filter
        of a default chat, it hid every child of the KB opened."""
        state = _make_state(
            agent_knowledge=[],
            available_connectors=[{"id": "conn-jira", "name": "Jira", "type": "JIRA"}],
            has_knowledge=True,
        )
        captured = await self._navigate_filters(
            state, node_id="kb-a", node_info={"nodeType": "app", "name": "Contracts"},
        )
        assert captured["parent_id"] == "kb-a"
        assert captured["connector_ids"] is None

    @pytest.mark.asyncio
    async def test_default_chat_with_only_an_attachment_browses_the_users_access(self) -> None:
        state = _make_state(
            agent_knowledge=[],
            kb=["vrid-1"],
            filters={"kb": ["vrid-1"]},
            attachment_record_ids=["vrid-1"],
            has_knowledge=True,
        )
        captured = await self._navigate_filters(state)
        assert captured["connector_ids"] is None

    @pytest.mark.asyncio
    async def test_strict_attachment_only_turn_names_nothing_outside_it(self) -> None:
        """A project turn with only attachments has no source to browse: what
        the listing returns is re-checked against the turn and dropped."""
        state = _make_state(
            agent_knowledge=[],
            kb=["vrid-1"],
            filters={"kb": ["vrid-1"], "strictScope": True},
            attachment_record_ids=["vrid-1"],
            available_connectors=[{"id": "conn-jira", "name": "Jira", "type": "JIRA"}],
            has_knowledge=True,
        )
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value=None)
        gp.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
        gp.check_access = AsyncMock(
            side_effect=lambda *_a, node_ids=(), **_k: AccessCheck(
                node_ids=frozenset(node_ids), node_ids_in_scope=frozenset(),
            ),
        )
        captured = {}

        async def capture_get_nodes(self_inner: object, **kwargs: object) -> MagicMock:
            captured.update(kwargs)
            return _make_knowledge_hub_response(
                items=[_make_node_item("jira-1", "Outside ticket")], total=1,
            )

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=capture_get_nodes,
        ):
            output = await KnowledgeGraph(state=state).navigate()

        assert captured["connector_ids"] == ["conn-jira"]
        assert "jira-1" not in str(output) and "Outside ticket" not in str(output)

    @pytest.mark.asyncio
    async def test_an_attachment_alone_does_not_limit_what_navigate_may_name(self) -> None:
        """Chat mode puts an attachment's id in kb; read as a picked app, it
        refused every knowledge base the user opened."""
        from app.agents.actions.knowledge_graph.ops.scope import (
            ids_within_scope,
            turn_picked_sources,
        )

        state = _make_state(
            agent_knowledge=[], filters={"kb": ["vrid-1"]}, attachment_record_ids=["vrid-1"], has_knowledge=True,
        )
        gp = state["graph_provider"]
        gp.check_access = AsyncMock()
        assert await ids_within_scope(state, gp, "user-key-1", "org-1", ["kb-a", "rec-1"]) == {"kb-a", "rec-1"}
        gp.check_access.assert_not_awaited()
        assert turn_picked_sources(state) is False

    @pytest.mark.asyncio
    async def test_an_attachment_next_to_a_picked_kb_limits_to_the_kb(self) -> None:
        from app.agents.actions.knowledge_graph.ops.scope import ids_within_scope

        state = _make_state(
            agent_knowledge=[], filters={"kb": ["kb-a", "vrid-1"]}, attachment_record_ids=["vrid-1"],
            has_knowledge=True,
        )
        gp = state["graph_provider"]
        gp.check_access = AsyncMock(return_value=AccessCheck(node_ids=frozenset(), node_ids_in_scope=frozenset()))
        with patch(
            "app.modules.retrieval.selection_scope.resolve_request_scopes", AsyncMock(return_value=(None, [])),
        ):
            await ids_within_scope(state, gp, "user-key-1", "org-1", ["rec-1"])
        scopes = gp.check_access.await_args.kwargs["scopes"]
        assert [scope.app_ids for scope in scopes] == [frozenset({"kb-a"})]


class TestNavigateDepthSingleQuery:
    """`depth` (1-3) on a record/folder parent is passed straight through to
    a single `get_nodes(flattened=True, depth=...)` call — no per-level
    fan-out. Rows below the immediate parent get their `level` backfilled
    via a separate `get_node_depths_batch()` call — see
    `GraphNavigator.navigate`."""

    def _state_on_epic(self, *, record_by_id=None):
        state = _make_state()
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value={
            "id": "epic1", "name": "SaaS Launch", "nodeType": "record", "subType": "EPIC",
            "connector": "JIRA", "webUrl": None, "indexingStatus": "COMPLETED",
        })
        gp.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
        gp.get_linked_records = AsyncMock(return_value=[])
        gp.get_record_by_id = AsyncMock(return_value=record_by_id)
        return state

    @pytest.mark.asyncio
    async def test_navigate_depth2_uses_single_query(self):
        """depth>1 on a record/folder parent calls `get_nodes()` (with
        `depth` passed through) and `get_node_depths_batch()` to backfill
        each row's level — rows from `get_nodes()` show up in the rendered
        output with their level markers."""
        state = self._state_on_epic()
        gp = state["graph_provider"]
        gp.get_node_depths_batch = AsyncMock(return_value={"story1": 1, "sub1": 2})

        story_item = _make_node_item("story1", "Payment Integration", "record", "STORY", has_children=True)
        sub_item = _make_node_item("sub1", "Stripe setup", "record", "SUBTASK")
        mock_resp = _make_knowledge_hub_response(items=[story_item, sub_item], total=2)
        mock_resp.typed_records = None

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            tool = KnowledgeGraph(state=state)
            success, text = await tool.navigate(node_id="epic1", depth=2)

        assert success
        gp.get_node_depths_batch.assert_called_once()
        assert "Level 2" in text
        assert f"record_id={_short_id_for(state, 'story1')}" in text
        assert f"record_id={_short_id_for(state, 'sub1')}" in text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("depth", "flattened"), [(1, False), (2, True)])
    async def test_depth1_browses_children_and_deeper_flattens_to_that_depth(self, depth, flattened) -> None:
        """depth 1 is a cursor-paged browse of the direct children, never a flatten of
        every descendant; depth d asks the flatten to stop at d."""
        state = self._state_on_epic()
        state["graph_provider"].get_node_depths_batch = AsyncMock(return_value={})
        get_nodes = AsyncMock(return_value=_make_knowledge_hub_response(items=[], total=0))

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=get_nodes,
        ):
            await KnowledgeGraph(state=state).navigate(node_id="epic1", depth=depth)

        assert get_nodes.await_args.kwargs["flattened"] is flattened
        assert get_nodes.await_args.kwargs["depth"] == depth

    @pytest.mark.asyncio
    async def test_navigate_depth2_app_parent_clamps_to_depth1(self):
        """An app parent with depth>1 never reaches the level-backfill
        step — its rows are recordGroups (is_record=False), so
        `get_node_depths_batch()` is not called."""
        state = _make_state()
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value={
            "id": "app-1", "name": "Jira", "nodeType": "app",
            "connector": "JIRA", "webUrl": None, "indexingStatus": None,
            "subType": "JIRA",
        })
        gp.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
        gp.get_node_depths_batch = AsyncMock()

        mock_resp = _make_knowledge_hub_response(items=[], total=0)
        mock_resp.typed_records = None
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            tool = KnowledgeGraph(state=state)
            success, _text = await tool.navigate(node_id="app-1", depth=2)

        assert success
        gp.get_node_depths_batch.assert_not_called()

    @pytest.mark.asyncio
    async def test_depth_omitted_does_not_call_depths_batch(self):
        """depth omitted (default 1) never calls get_node_depths_batch —
        only the plain get_nodes browse path."""
        state = self._state_on_epic()
        gp = state["graph_provider"]
        gp.get_node_depths_batch = AsyncMock()
        story_item = _make_node_item("story1", "Payment Integration", "record", "STORY", has_children=True)
        mock_resp = _make_knowledge_hub_response(items=[story_item], total=1)
        mock_resp.typed_records = None

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            tool = KnowledgeGraph(state=state)
            success, _text = await tool.navigate(node_id="epic1")

        assert success
        gp.get_node_depths_batch.assert_not_called()

    @pytest.mark.asyncio
    async def test_depth_clamped_to_max_three(self):
        """depth=99 must not crash — it clamps to the depth=3 cap and that
        clamped value is what reaches get_nodes()."""
        state = self._state_on_epic()
        gp = state["graph_provider"]
        gp.get_node_depths_batch = AsyncMock(return_value={})

        captured = {}

        async def capture_get_nodes(self_inner, **kwargs):
            captured.update(kwargs)
            mock_resp = _make_knowledge_hub_response(items=[], total=0)
            mock_resp.typed_records = None
            return mock_resp

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=capture_get_nodes,
        ):
            tool = KnowledgeGraph(state=state)
            success, _text = await tool.navigate(node_id="epic1", depth=99)

        assert success
        assert captured.get("depth") == 3

    @pytest.mark.asyncio
    async def test_depth_ignored_on_page_greater_than_one(self):
        """depth is still passed through to get_nodes() on page>1 (the
        level-backfill call has no page guard) — the tool call simply
        succeeds and returns the requested page."""
        state = self._state_on_epic()
        gp = state["graph_provider"]
        gp.get_node_depths_batch = AsyncMock(return_value={"story1": 2})
        story_item = _make_node_item("story1", "Payment Integration", "record", "STORY", has_children=True)
        mock_resp = _make_knowledge_hub_response(items=[story_item], total=1, page=2)
        mock_resp.typed_records = None

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            tool = KnowledgeGraph(state=state)
            success, _text = await tool.navigate(node_id="epic1", depth=2, page=2)

        assert success

    @pytest.mark.asyncio
    async def test_depth2_reuses_same_scope_and_time_range(self):
        """The get_nodes() call at depth>1 must carry the same parent id
        and time-range filters as an equivalent depth=1 call would."""
        state = self._state_on_epic()
        gp = state["graph_provider"]
        gp.get_node_depths_batch = AsyncMock(return_value={})

        captured = {}

        async def capture_get_nodes(self_inner, **kwargs):
            captured.update(kwargs)
            mock_resp = _make_knowledge_hub_response(items=[], total=0)
            mock_resp.typed_records = None
            return mock_resp

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=capture_get_nodes,
        ):
            tool = KnowledgeGraph(state=state)
            success, _text = await tool.navigate(
                node_id="epic1", depth=2, created_after="2026-07-01"
            )

        assert success
        assert captured.get("parent_id") == "epic1"
        assert captured.get("created_at") is not None
        assert captured["created_at"]["gte"] is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("created_before", "lte"), [
        ("2026-03-29", None),
        ("2026-03-28", 1774742399999),
    ], ids=["the-agents-today", "before-today"])
    async def test_an_upper_bound_at_the_agents_today_is_not_applied(
        self, created_before: str, lte: int | None,
    ) -> None:
        state = self._state_on_epic()
        state.update(current_time="2026-03-29T09:30:00Z", timezone="UTC")
        state["graph_provider"].get_node_depths_batch = AsyncMock(return_value={})
        captured = {}

        async def capture_get_nodes(self_inner, **kwargs) -> MagicMock:
            captured.update(kwargs)
            mock_resp = _make_knowledge_hub_response(items=[], total=0)
            mock_resp.typed_records = None
            return mock_resp

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=capture_get_nodes,
        ):
            success, _text = await KnowledgeGraph(state=state).navigate(
                node_id="epic1", created_after="2026-01-01", created_before=created_before,
            )

        assert success
        assert captured["created_at"] == {"gte": 1767225600000, "lte": lte}


class TestDepth2ContextEnrichment:
    """depth>1 rows get enriched with `Record.to_llm_context()` metadata via
    typed Records returned by `get_nodes(include_typed_records=True)` — see
    `GraphNavigator._enrich_rows_from_typed_records`."""

    def _state_on_folder(self):
        state = _make_state()
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value={
            "id": "folder1", "name": "Project Docs", "nodeType": "folder",
            "connector": "GOOGLE_DRIVE", "webUrl": None,
            "indexingStatus": None, "subType": None,
        })
        gp.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
        gp.get_linked_records = AsyncMock(return_value=[])
        return state

    @pytest.mark.asyncio
    async def test_context_summary_enriched_from_typed_records(self):
        state = self._state_on_folder()
        gp = state["graph_provider"]

        mock_record = MagicMock()
        mock_record.to_llm_context.return_value = (
            "Record ID: t1\nName: Fix login\n"
            "* Status: In Progress\n* Priority: High\n* Assignee: Dana"
        )

        item = _make_node_item("t1", "Fix login", "record", "TICKET")
        mock_resp = _make_knowledge_hub_response(items=[item], total=1)
        mock_resp.typed_records = {"t1": mock_record}

        gp.get_node_depths_batch = AsyncMock(return_value={"t1": 1})
        gp.get_record_by_id = AsyncMock(return_value=None)

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            tool = KnowledgeGraph(state=state)
            success, text = await tool.navigate(node_id="folder1", depth=2)

        assert success
        assert "Status: In Progress" in text
        assert "Priority: High" in text
        assert "Assignee: Dana" in text


    @pytest.mark.asyncio
    async def test_a_hidden_link_is_not_filled_in_from_the_typed_record(self) -> None:
        state = self._state_on_folder()
        gp = state["graph_provider"]
        record = MagicMock(weburl="https://console.example.com/bucket/item.pdf", hide_weburl=True)
        record.to_llm_context.return_value = "Record ID: f1\nName: item.pdf"
        item = _make_node_item("f1", "item.pdf", "record", "FILE")
        mock_resp = _make_knowledge_hub_response(items=[item], total=1)
        mock_resp.typed_records = {"f1": record}
        gp.get_node_depths_batch = AsyncMock(return_value={"f1": 1})
        gp.get_record_by_id = AsyncMock(return_value=None)

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            success, text = await KnowledgeGraph(state=state).navigate(node_id="folder1", depth=2)

        assert success
        assert "console.example.com" not in text


class TestNavigateNameFilter:
    @pytest.mark.asyncio
    async def test_navigate_without_name_filter(self):
        """navigate() works without name_filter (removed from public API)."""
        state = _make_state()
        graph_provider = state["graph_provider"]
        graph_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        graph_provider.get_knowledge_hub_node_access = AsyncMock(return_value=None)

        mock_resp = _make_knowledge_hub_response(items=[], total=0)
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            tool = KnowledgeGraph(state=state)
            success, _ = await tool.navigate()
        assert success


class TestNavigateRecordIdShorteningFlag:
    """`enable_record_id_shortening` is opt-in and disabled by default (see
    `ChatQuery.enableRecordIdShortening`) — these pin the flag-off default
    behavior against `TestNavigateExposesRecordMetadata`'s flag-on cases."""

    def _state_on_ticket(self, *, enable_record_id_shortening: bool | None):
        overrides = (
            {} if enable_record_id_shortening is None
            else {"enable_record_id_shortening": enable_record_id_shortening}
        )
        state = _make_state(**overrides)
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value={
            "id": "rec1",
            "name": "SaaS launch",
            "nodeType": "record",
            "subType": "TICKET",
            "connector": "JIRA",
            "webUrl": "https://example.atlassian.net/browse/PA-1787",
            "indexingStatus": "COMPLETED",
        })
        gp.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
        gp.get_linked_records = AsyncMock(return_value=[])
        gp.get_record_by_id = AsyncMock(return_value=_ticket_record())
        return state

    async def _navigate(self, state, node_id="rec1"):
        mock_resp = _make_knowledge_hub_response(items=[], total=0)
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            return await KnowledgeGraph(state=state).navigate(node_id=node_id)

    @pytest.mark.asyncio
    async def test_flag_off_shows_full_record_id_verbatim(self):
        """`enable_record_id_shortening=False` (the production default) — the
        full id must appear as-is and no shortener should have been minted."""
        state = self._state_on_ticket(enable_record_id_shortening=False)

        success, text = await self._navigate(state)

        assert success
        assert "Record ID: rec1" in text
        assert state.get("record_id_shortener") is None

    @pytest.mark.asyncio
    async def test_flag_on_shows_short_label_not_full_id(self):
        state = self._state_on_ticket(enable_record_id_shortening=True)

        success, text = await self._navigate(state)

        assert success
        short_id = _short_id_for(state, "rec1")
        assert short_id != "rec1"
        assert f"Record ID: {short_id}" in text
        assert "Record ID: rec1" not in text

    @pytest.mark.asyncio
    async def test_flag_off_node_id_passed_through_unresolved(self):
        """With the flag off, a `node_id` the model passes in is never run
        through `.resolve()` — there's no shortener to resolve against, and
        the raw id must reach the graph provider unchanged."""
        state = self._state_on_ticket(enable_record_id_shortening=False)
        gp = state["graph_provider"]

        await self._navigate(state, node_id="rec1")

        assert state.get("record_id_shortener") is None
        gp.get_knowledge_hub_node_access.assert_awaited()
        assert gp.get_knowledge_hub_node_access.await_args.kwargs.get("node_id") == "rec1"


class TestTimeRangeToKhFilters:
    """`time_range_to_kh_filters` bridges `ops.time_range.parse_time_range`'s
    output shape (source_created_after_ms/... keys) to the {"gte":, "lte":}
    shape `KnowledgeHubService.get_nodes()` expects for created_at/updated_at."""

    def test_none_time_range_returns_none_none(self):
        assert time_range_to_kh_filters(None) == (None, None)

    def test_empty_dict_returns_none_none(self):
        assert time_range_to_kh_filters({}) == (None, None)

    def test_created_after_only(self):
        created_at, updated_at = time_range_to_kh_filters({"source_created_after_ms": 100})
        assert created_at == {"gte": 100, "lte": None}
        assert updated_at is None

    def test_created_before_only(self):
        created_at, updated_at = time_range_to_kh_filters({"source_created_before_ms": 200})
        assert created_at == {"gte": None, "lte": 200}
        assert updated_at is None

    def test_modified_after_and_before(self):
        created_at, updated_at = time_range_to_kh_filters({
            "source_updated_after_ms": 300,
            "source_updated_before_ms": 400,
        })
        assert created_at is None
        assert updated_at == {"gte": 300, "lte": 400}

    def test_both_created_and_modified_present(self):
        created_at, updated_at = time_range_to_kh_filters({
            "source_created_after_ms": 100,
            "source_updated_before_ms": 400,
        })
        assert created_at == {"gte": 100, "lte": None}
        assert updated_at == {"gte": None, "lte": 400}


class TestTimeRangeErrorMessage:
    def test_extracts_message_field(self):
        import json
        err = json.dumps({"status": "error", "message": "bad date"})
        assert _time_range_error_message(err) == "bad date"

    def test_non_json_string_passed_through_unchanged(self):
        assert _time_range_error_message("not json") == "not json"


class TestNavigateArgsSummaryTimeFilters:
    def test_created_filter_mentioned(self):
        summary = _navigate_args_summary({"created_after": "2026-07-01"})
        assert "time-filtered" in summary
        assert "created" in summary

    def test_modified_filter_mentioned(self):
        summary = _navigate_args_summary({"modified_before": "2026-07-01"})
        assert "time-filtered" in summary
        assert "modified" in summary

    def test_no_time_filters_not_mentioned(self):
        summary = _navigate_args_summary({"node_id": "rec1"})
        assert "time-filtered" not in summary


class TestNavigateTimeFilters:
    """created_after/created_before/modified_after/modified_before on
    navigate() — parsed via the same `ops.time_range.parse_time_range` as
    knowledgegraph__search, then bridged to KnowledgeHubService's
    created_at/updated_at {"gte":, "lte":} dicts."""

    def _state(self):
        state = _make_state()
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value=None)
        return state

    async def _navigate_capturing(self, state, **kwargs):
        captured = {}
        mock_resp = _make_knowledge_hub_response(items=[], total=0)

        async def capture_get_nodes(self_inner, **inner_kwargs):
            captured.update(inner_kwargs)
            return mock_resp

        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=capture_get_nodes,
        ):
            result = await KnowledgeGraph(state=state).navigate(**kwargs)
        return result, captured

    @pytest.mark.asyncio
    async def test_created_after_only(self):
        (success, _text), captured = await self._navigate_capturing(
            self._state(), created_after="2026-07-01"
        )
        assert success
        assert captured["created_at"]["gte"] is not None
        assert captured["created_at"]["lte"] is None
        assert captured.get("updated_at") is None

    @pytest.mark.asyncio
    async def test_created_before_only(self):
        (success, _text), captured = await self._navigate_capturing(
            self._state(), created_before="2026-07-31"
        )
        assert success
        assert captured["created_at"]["gte"] is None
        assert captured["created_at"]["lte"] is not None

    @pytest.mark.asyncio
    async def test_created_after_and_before(self):
        (success, _text), captured = await self._navigate_capturing(
            self._state(), created_after="2026-07-01", created_before="2026-07-31"
        )
        assert success
        assert captured["created_at"]["gte"] is not None
        assert captured["created_at"]["lte"] is not None

    @pytest.mark.asyncio
    async def test_modified_after_and_before(self):
        (success, _text), captured = await self._navigate_capturing(
            self._state(), modified_after="2026-07-01", modified_before="2026-07-31"
        )
        assert success
        assert captured.get("created_at") is None
        assert captured["updated_at"]["gte"] is not None
        assert captured["updated_at"]["lte"] is not None

    @pytest.mark.asyncio
    async def test_created_and_modified_together(self):
        (success, _text), captured = await self._navigate_capturing(
            self._state(), created_after="2026-07-01", modified_after="2026-07-15"
        )
        assert success
        assert captured["created_at"]["gte"] is not None
        assert captured["updated_at"]["gte"] is not None

    @pytest.mark.asyncio
    async def test_no_time_filters_get_nodes_receives_none(self):
        (success, _text), captured = await self._navigate_capturing(self._state())
        assert success
        assert captured.get("created_at") is None
        assert captured.get("updated_at") is None

    @pytest.mark.asyncio
    async def test_invalid_iso_string_returns_error_without_calling_get_nodes(self):
        state = self._state()
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(side_effect=AssertionError("get_nodes must not be called on bad input")),
        ):
            tool = KnowledgeGraph(state=state)
            out = await tool.navigate(created_after="not-a-date")
        assert not out.success and out.error_code == "invalid_call"
        text = out.error or ""
        assert "not a valid ISO 8601 date" in text

    @pytest.mark.asyncio
    async def test_naive_datetime_without_timezone_rejected(self):
        """A full datetime with no timezone offset is rejected outright
        (not silently assumed to be UTC) — the ambiguity is a strong signal
        the LLM guessed a timezone. Date-only strings ('2026-07-01') are
        still accepted and interpreted as UTC — see test_created_after_only."""
        state = self._state()
        tool = KnowledgeGraph(state=state)
        out = await tool.navigate(created_after="2026-07-01T00:00:00")
        assert not out.success and out.error_code == "invalid_call"
        text = out.error or ""
        assert "timezone" in text.lower()

    @pytest.mark.asyncio
    async def test_inverted_range_returns_error(self):
        state = self._state()
        tool = KnowledgeGraph(state=state)
        out = await tool.navigate(
            created_after="2026-07-31", created_before="2026-07-01"
        )
        assert not out.success and out.error_code == "invalid_call"
        text = out.error or ""
        assert "on or before" in text.lower() or "inverted" in text.lower()

    @pytest.mark.asyncio
    async def test_future_created_after_returns_error(self):
        state = self._state()
        tool = KnowledgeGraph(state=state)
        out = await tool.navigate(created_after="2099-01-01")
        assert not out.success and out.error_code == "invalid_call"
        text = out.error or ""
        assert "future" in text.lower()


class TestNavigateSparseResultHint:
    """When time filters were applied and few/no rows come back, the tool
    appends a retry nudge — but never on a plain, unfiltered empty listing,
    which already has its own "(no children)"/"(no items at root...)" text."""

    def _state(self):
        state = _make_state()
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value=None)
        return state

    @pytest.mark.asyncio
    async def test_hint_shown_when_time_filtered_and_empty(self):
        mock_resp = _make_knowledge_hub_response(items=[], total=0)
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            tool = KnowledgeGraph(state=self._state())
            success, text = await tool.navigate(created_after="2026-07-01")
        assert success
        assert "widen" in text.lower()
        assert "retry without time filters" in text.lower()

    @pytest.mark.asyncio
    async def test_hint_absent_without_time_filters_even_if_empty(self):
        mock_resp = _make_knowledge_hub_response(items=[], total=0)
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            tool = KnowledgeGraph(state=self._state())
            success, text = await tool.navigate()
        assert success
        assert "widen" not in text.lower()

    @pytest.mark.asyncio
    async def test_hint_absent_when_time_filtered_with_enough_rows(self):
        items = [_make_node_item(f"item{i}", f"Item {i}") for i in range(3)]
        mock_resp = _make_knowledge_hub_response(items=items, total=3)
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            tool = KnowledgeGraph(state=self._state())
            success, text = await tool.navigate(created_after="2026-07-01")
        assert success
        assert "widen" not in text.lower()


class TestNavigateTimestampRendering:
    """Rows print a compact `created: YYYY-MM-DD` when the underlying
    NodeItem carries a non-zero source creation timestamp."""

    def _state(self):
        state = _make_state()
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_node_access = AsyncMock(return_value=None)
        return state

    @pytest.mark.asyncio
    async def test_created_date_shown_on_child_row(self):
        created_ms = int(datetime(2026, 7, 1, tzinfo=timezone.utc).timestamp() * 1000)
        item = _make_node_item("child1", "Some doc", created_at=created_ms)
        mock_resp = _make_knowledge_hub_response(items=[item], total=1)
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            tool = KnowledgeGraph(state=self._state())
            success, text = await tool.navigate()
        assert success
        assert "created: 2026-07-01" in text

    @pytest.mark.asyncio
    async def test_zero_timestamp_omits_created_label(self):
        item = _make_node_item("child1", "Some doc", created_at=0)
        mock_resp = _make_knowledge_hub_response(items=[item], total=1)
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=mock_resp),
        ):
            tool = KnowledgeGraph(state=self._state())
            success, text = await tool.navigate()
        assert success
        assert "created:" not in text


class TestNavigateFailedListing:
    """A listing that failed (a busy or out-of-memory graph on a huge app) read as "(no children)"."""

    @staticmethod
    async def _navigate_failing_with(error: str, code: int) -> tuple[bool, str]:
        state = _make_state()
        gp = state["graph_provider"]
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        gp.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
        gp.get_knowledge_hub_node_access = AsyncMock(return_value=None)
        failed = _make_knowledge_hub_response(items=[])
        failed.success = False
        failed.error = error
        failed.errorCode = code
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=failed),
        ):
            return await KnowledgeGraph(state=state).navigate()

    @pytest.mark.asyncio
    async def test_a_failed_listing_is_reported_not_shown_as_empty(self) -> None:
        success, text = await self._navigate_failing_with(
            "The listing is busy right now. Please try again in a few seconds.", 503,
        )

        assert not success
        assert text == "Listing failed: The listing is busy right now. Please try again in a few seconds."
        assert "no children" not in text

    @pytest.mark.asyncio
    async def test_a_page_past_the_walk_names_what_navigate_takes(self) -> None:
        state = _make_state()
        state["graph_provider"].get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        listing = AsyncMock(return_value=_make_knowledge_hub_response(items=[]))
        with patch("app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes", new=listing):
            success, text = await KnowledgeGraph(state=state).navigate(page=51)

        assert not success
        assert text.startswith("Listing failed: Page 51 is past the last page reached by number (50).")
        assert "Pass the cursor printed with a previous page" in text
        assert "larger limit" in text
        listing.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_page_past_the_walk_is_reached_by_cursor(self) -> None:
        state = _make_state(config_service=AsyncMock())
        state["graph_provider"].get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        listing = AsyncMock(return_value=_make_knowledge_hub_response(items=[_make_node_item("r51", "Fifty-one")]))
        with patch("app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes", new=listing):
            success, text = await KnowledgeGraph(state=state).navigate(page=51, cursor="tok-51")

        assert success, text
        assert listing.await_args.kwargs["cursor"] == "tok-51"
        assert "Fifty-one" in text

    @pytest.mark.asyncio
    async def test_only_a_listing_too_large_to_read_points_to_a_name_query(self) -> None:
        success, text = await self._navigate_failing_with(
            "This view has too many records to list at once. Open a folder, or narrow by search.", 422,
        )

        assert not success
        assert text.startswith("Listing failed: This view has too many records to list at once.")
        assert "knowledgegraph__list_files with a name query" in text
