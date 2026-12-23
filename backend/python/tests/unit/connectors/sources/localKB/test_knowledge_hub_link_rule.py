"""Knowledge Hub rows give a node's link by the record-link rule: a link the node hides is not given, a link that may
spell folders is a record's or folder's own page (none for a group), and the rows a connection limit names read the
hide flag from the store, so it reaches the rule."""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.modules.retrieval import selection_scope
from app.modules.retrieval.selection_scope import NamedNode, readable_named_nodes
from app.services.graph_db.interface.graph_db_provider import AccessCheck

ONEDRIVE_LINK = "https://contoso-my.sharepoint.com/personal/a/Documents/Board%20Only/plan.docx"
CONSOLE_LINK = "https://console.example/buckets/finance/plan.docx"


def _service() -> KnowledgeHubService:
    service = KnowledgeHubService.__new__(KnowledgeHubService)
    service.graph_provider = MagicMock()
    service._resolve_user = AsyncMock(return_value=None)
    return service


@pytest.mark.parametrize(("node_type", "connector", "link", "hide", "expected"), [
    ("record", "CONFLUENCE", "https://acme.atlassian.net/wiki/spaces/K/pages/1/T", None,
     "https://acme.atlassian.net/wiki/spaces/K/pages/1/T"),
    ("record", "S3", CONSOLE_LINK, True, None),
    ("record", "CONFLUENCE", "https://acme.atlassian.net/wiki/spaces/K/pages/1/T", True, None),
    ("record", "ONEDRIVE", ONEDRIVE_LINK, None, "/record/r1"),
    ("folder", "ONEDRIVE", ONEDRIVE_LINK, None, "/record/r1"),
    ("recordGroup", "ONEDRIVE", ONEDRIVE_LINK, None, None),
    ("record", None, ONEDRIVE_LINK, None, "/record/r1"),
])
def test_a_row_gives_the_link_the_rule_answers(node_type, connector, link, hide, expected) -> None:
    from app.models.entities import remember_app_types

    remember_app_types({"app-1": connector or "OneDrive"})      # the row's app, as the store holds it
    doc: dict[str, Any] = {"id": "r1", "name": "plan.docx", "nodeType": node_type, "connector": connector,
                           "connectorName": connector, "connectorId": "app-1", "webUrl": link, "hideWeburl": hide}
    assert _service()._doc_to_node_item(doc).webUrl == expected


@pytest.mark.parametrize("stored", ["KB", None, "JIRA"])
def test_a_row_whose_stored_name_is_not_its_apps_gives_its_page(stored: str | None) -> None:
    """The row's app decides, and the name the record holds must be that app's."""
    from app.models.entities import remember_app_types

    remember_app_types({"app-1": "Confluence"})
    doc: dict[str, Any] = {"id": "r1", "name": "page", "nodeType": "record", "connector": "Confluence",
                           "connectorName": stored, "connectorId": "app-1",
                           "webUrl": "https://acme.atlassian.net/wiki/spaces/K/pages/1/T"}
    assert _service()._doc_to_node_item(doc).webUrl == "/record/r1"


async def test_a_named_file_that_hides_its_link_is_listed_without_it() -> None:
    named = [NamedNode(key="records", id="r1", doc={"recordName": "plan.docx", "connectorName": "S3",
                                                    "webUrl": CONSOLE_LINK, "hideWeburl": True})]
    [item] = await _service().named_node_items("u-1", "o-1", named)
    assert item.webUrl is None


class _ProjectingStore:
    """Answers only the fields asked for, as the providers do."""

    def __init__(self, docs: dict[str, dict[str, Any]]) -> None:
        self.docs = docs

    async def check_access(self, user_key, org_id, *, node_ids=(), scopes=(), **_: object) -> AccessCheck:
        return AccessCheck(node_ids=frozenset(node_ids), node_ids_in_scope=frozenset(node_ids))

    async def get_nodes_by_field_in(self, collection, field_name, values, return_fields=None, **_: object) -> list:
        return [{f: d[f] for f in return_fields if f in d} for d in self.docs.get(collection, {}).values()
                if d.get(field_name) in set(values)]


@pytest.mark.parametrize(("key", "collection"), [
    ("records", CollectionNames.RECORDS.value), ("recordGroups", CollectionNames.RECORD_GROUPS.value),
])
async def test_a_named_node_is_read_with_its_hide_flag(key: str, collection: str) -> None:
    """Without the flag in the read, a named node that hides its link (an object-store console link) shows it."""
    store = _ProjectingStore({collection: {"n1": {"id": "n1", "connectorName": "S3", "webUrl": CONSOLE_LINK,
                                                  "hideWeburl": True}}})
    [node] = await readable_named_nodes(store, "ukey", "o-1", {key: ["n1"]}, [])
    assert node.doc.get("hideWeburl") is True
    assert "hideWeburl" in selection_scope._NAMED_FIELDS[collection]


def test_an_app_row_keeps_the_page_the_listing_builds_for_it() -> None:
    doc: dict[str, Any] = {"id": "app-9", "name": "Box", "nodeType": "app", "connector": "BOX", "connectorId": "app-9",
                           "webUrl": "/app/app-9", "hideWeburl": None}
    assert _service()._doc_to_node_item(doc).webUrl == "/app/app-9"
    other = {**doc, "webUrl": "https://box.example/folder/1"}
    assert _service()._doc_to_node_item(other).webUrl is None, "only the page built from the app's own id"
