"""A link that spells folders (OneDrive and SharePoint Graph ``webUrl``, Dropbox home paths) never reaches the agent
from a stored copy: navigate's current node and related rows, and lookup's dict matches and gap fill, answer the
record's own page instead, as the record header does."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.actions.knowledge_graph.models import LookupMatch
from app.agents.actions.knowledge_graph.navigator import _linked_dict_to_row
from app.agents.actions.knowledge_graph.resolver import RecordResolver, _record_to_match
from app.models.entities import answered_link, remember_app_types
from app.services.graph_db.interface.graph_db_provider import AccessCheck

_ONEDRIVE_URL = "https://contoso-my.sharepoint.com/personal/dana/Documents/Board%20Secret/plan.docx"
_SHAREPOINT_URL = "https://contoso.sharepoint.com/sites/Legal/Shared%20Documents/Merger%20Hidden/memo.docx"
_DROPBOX_URL = "https://www.dropbox.com/home/Layoffs%202027/list.xlsx"
_HIDDEN = ("Board%20Secret", "Merger%20Hidden", "Layoffs%202027")


class TestAnsweredLink:
    def test_a_source_whose_links_spell_folders_answers_the_record_page(self) -> None:
        assert answered_link(_ONEDRIVE_URL, False, "ONEDRIVE", "r1", connector_id="app") == "/record/r1"
        assert answered_link(_SHAREPOINT_URL, None, "SHAREPOINT ONLINE", "r1", connector_id="app") == "/record/r1"
        assert answered_link(_DROPBOX_URL, False, "DROPBOX", "r1", connector_id="app") == "/record/r1"

    def test_an_unknown_source_answers_the_record_page(self) -> None:
        assert answered_link("https://x.example/a/b", False, None, "r1", connector_id="app") == "/record/r1"

    def test_a_group_of_such_a_source_answers_no_link(self) -> None:
        assert answered_link(_SHAREPOINT_URL, False, "SHAREPOINT ONLINE", "g1", connector_id="app", is_record=False) is None

    def test_an_item_only_link_is_kept(self) -> None:
        remember_app_types({"app": "Box"})      # the record's own app, as the store holds it
        assert answered_link("https://app.box.com/file/42", False, "BOX", "r1", connector_id="app") == "https://app.box.com/file/42"

    def test_a_hidden_or_absent_link_is_none(self) -> None:
        remember_app_types({"app": "Box"})
        assert answered_link("https://app.box.com/file/42", True, "BOX", "r1", connector_id="app") is None
        assert answered_link(None, False, "ONEDRIVE", "r1", connector_id="app") is None


def test_a_related_row_answers_the_record_page() -> None:
    row = _linked_dict_to_row({"id": "r2", "name": "memo", "connectorName": "SHAREPOINT ONLINE", "webUrl": _SHAREPOINT_URL})
    assert row.web_url == "/record/r2"


def test_a_dict_match_answers_the_record_page() -> None:
    match = _record_to_match({"_key": "r3", "recordName": "list", "connectorName": "DROPBOX", "webUrl": _DROPBOX_URL}, "x")
    assert match is not None and match.web_url == "/record/r3"


@pytest.mark.asyncio
async def test_a_gap_filled_from_the_node_answers_the_record_page() -> None:
    graph = AsyncMock()
    graph.get_knowledge_hub_node_access = AsyncMock(return_value={
        "id": "r4", "name": "plan", "nodeType": "record", "connector": "ONEDRIVE", "webUrl": _ONEDRIVE_URL,
    })
    resolver = RecordResolver(graph, MagicMock(), "org-1", "user-1", "uk-1", [])
    match = LookupMatch(id="r4", name="plan", record_type=None, connector_name="ONEDRIVE", web_url=None,
                        indexing_status=None, identifier_used="x")

    (gated,) = await resolver._gated("x", [match])

    assert gated.web_url == "/record/r4"


def _grant_asked(_user_key, _org_id, node_ids=(), **_kwargs) -> AccessCheck:
    ids = frozenset(i for i in (node_ids or ()) if i)
    return AccessCheck(node_ids=ids, node_ids_in_scope=ids)


@pytest.mark.asyncio
async def test_navigate_names_no_hidden_folder_through_a_link() -> None:
    """With the record not loaded the header prints the current node's URL itself; related rows carry theirs."""
    gp = AsyncMock()
    gp.get_knowledge_hub_filter_options = AsyncMock(return_value={"apps": []})
    gp.check_access = AsyncMock(side_effect=_grant_asked)
    gp.get_selection_nodes = AsyncMock(return_value={"groups": [], "records": []})
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
    gp.get_knowledge_hub_node_access = AsyncMock(return_value={
        "id": "rec1", "name": "plan.docx", "nodeType": "record", "subType": "FILE",
        "connector": "ONEDRIVE", "webUrl": _ONEDRIVE_URL, "indexingStatus": "COMPLETED",
    })
    gp.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
    gp.get_linked_records = AsyncMock(return_value=[
        {"id": "rec2", "name": "memo.docx", "connectorName": "SHAREPOINT ONLINE", "webUrl": _SHAREPOINT_URL,
         "relationshipType": "RELATED"},
    ])
    gp.get_record_by_id = AsyncMock(return_value=None)
    state = {
        "org_id": "org-1", "user_id": "user-1", "graph_provider": gp, "logger": MagicMock(),
        "agent_knowledge": [{"connectorId": "conn-od", "type": "ONEDRIVE"}],
    }
    resp = MagicMock(success=True, items=[], error=None)
    resp.pagination = MagicMock(page=1, limit=20, totalItems=0, hasNext=False, hasPrev=False,
                                totalCapped=False, nextCursor=None)

    with patch(
        "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
        new=AsyncMock(return_value=resp),
    ):
        success, text = await KnowledgeGraph(state=state).navigate(node_id="rec1")

    assert success, text
    for folder in _HIDDEN:
        assert folder not in text
    assert "/record/rec1" in text
    assert "/record/rec2" in text


@pytest.mark.asyncio
async def test_a_related_record_of_a_source_that_keeps_links_keeps_its_link() -> None:
    """The linked rows carry their record's app, and navigate learns its type before the link rule reads it."""
    from app.models.entities import forget_app_types

    box_link = "https://app.box.com/file/123"
    gp = AsyncMock()
    gp.get_knowledge_hub_filter_options = AsyncMock(return_value={"apps": []})
    gp.check_access = AsyncMock(side_effect=_grant_asked)
    gp.get_selection_nodes = AsyncMock(return_value={"groups": [], "records": []})
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
    gp.get_knowledge_hub_node_access = AsyncMock(return_value={
        "id": "rec1", "name": "plan.docx", "nodeType": "record", "subType": "FILE",
        "connector": "ONEDRIVE", "webUrl": _ONEDRIVE_URL, "indexingStatus": "COMPLETED",
    })
    gp.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
    gp.get_linked_records = AsyncMock(return_value=[
        {"id": "rec2", "name": "memo.docx", "connectorName": "BOX", "connectorId": "box-app", "webUrl": box_link,
         "relationshipType": "RELATED"},
    ])
    gp.get_record_by_id = AsyncMock(return_value=None)
    gp.get_document = AsyncMock(side_effect=lambda key, coll: {"_key": key, "type": "Box"}
                                if (key, coll) == ("box-app", "apps") else None)
    state = {
        "org_id": "org-1", "user_id": "user-1", "graph_provider": gp, "logger": MagicMock(),
        "agent_knowledge": [{"connectorId": "conn-od", "type": "ONEDRIVE"}],
    }
    resp = MagicMock(success=True, items=[], error=None)
    resp.pagination = MagicMock(page=1, limit=20, totalItems=0, hasNext=False, hasPrev=False,
                                totalCapped=False, nextCursor=None)
    forget_app_types()
    try:
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=resp),
        ):
            success, text = await KnowledgeGraph(state=state).navigate(node_id="rec1")
    finally:
        forget_app_types()
    assert success, text
    assert box_link in text and "/record/rec2" not in text


@pytest.mark.asyncio
async def test_the_opened_record_of_a_source_that_keeps_links_keeps_its_link() -> None:
    """The opened node's app is learned before its link is decided: the catalog may have been built without it (a
    failed or earlier lookup), and the link is fixed before any later lookup could learn it."""
    from app.models.entities import forget_app_types

    box_link = "https://app.box.com/file/123"
    gp = AsyncMock()
    gp.get_knowledge_hub_filter_options = AsyncMock(return_value={"apps": []})
    gp.check_access = AsyncMock(side_effect=_grant_asked)
    gp.get_selection_nodes = AsyncMock(return_value={"groups": [], "records": []})
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
    gp.get_knowledge_hub_node_access = AsyncMock(return_value={
        "id": "rec1", "name": "plan.docx", "nodeType": "record", "subType": "FILE",
        "connector": "BOX", "connectorId": "box-app", "webUrl": box_link, "indexingStatus": "COMPLETED",
    })
    gp.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
    gp.get_linked_records = AsyncMock(return_value=[])
    gp.get_record_by_id = AsyncMock(return_value=None)
    gp.get_document = AsyncMock(side_effect=lambda key, coll: {"_key": key, "type": "Box"}
                                if (key, coll) == ("box-app", "apps") else None)
    state = {
        "org_id": "org-1", "user_id": "user-1", "graph_provider": gp, "logger": MagicMock(),
        "agent_knowledge": [{"connectorId": "conn-od", "type": "ONEDRIVE"}],
    }
    resp = MagicMock(success=True, items=[], error=None)
    resp.pagination = MagicMock(page=1, limit=20, totalItems=0, hasNext=False, hasPrev=False,
                                totalCapped=False, nextCursor=None)
    forget_app_types()
    try:
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=resp),
        ):
            success, text = await KnowledgeGraph(state=state).navigate(node_id="rec1")
    finally:
        forget_app_types()
    assert success, text
    assert box_link in text and "/record/rec1" not in text
