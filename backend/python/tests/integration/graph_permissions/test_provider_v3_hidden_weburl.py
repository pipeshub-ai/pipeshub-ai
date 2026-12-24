"""A record that hides its source link (``hideWeburl``) is listed, opened and linked in the knowledge hub without it on
Neo4j and ArangoDB; a record that shows it keeps it. The same tree on PostgreSQL:
``tests/integration/graph_db/postgres/test_kh_hidden_weburl.py``."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest

from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.migrations.bucket_group_link_migration import run_bucket_group_link_migration
from app.modules.retrieval.selection_scope import readable_named_nodes

from .fixture_graph import (
    GROUP_G,
    ORG,
    USER_U,
    USER_V,
    _principals,
    app,
    bt,
    ip,
    nr,
    perm,
    rec,
    rg,
    user_app,
)
from .loaders import arango_shape, load_into_arango, load_into_neo4j

pytestmark = pytest.mark.integration

APP = "hw-app"
HIDDEN_LINK = "https://console.example.com/bucket/hidden.pdf"
SHOWN_LINK = "https://drive.example.com/shown.pdf"
BUCKET_LINK = "https://console.example.com/bucket"
# Records of the S3 app, named as its connector writes them (the link rule checks the name against the app).
FILE = {"record_type": "FILE", "connector_id": APP, "connectorName": "S3", "mimeType": "application/pdf"}


def _graph() -> tuple[list, list]:
    principal_nodes, principal_edges = _principals()
    files = [
        rec("hw-hidden", "Hidden", webUrl=HIDDEN_LINK, hideWeburl=True, **FILE),
        rec("hw-shown", "Shown", webUrl=SHOWN_LINK, hideWeburl=False, **FILE),
    ]
    nodes = [
        *principal_nodes,
        app(APP, "Bucket", connector="S3", app_group="Amazon"),
        rg("hw-bucket", "Bucket", group_type="BUCKET", connector="S3", connectorId=APP,
           webUrl=BUCKET_LINK, hideWeburl=True),
        # Written before bucket groups hid their link: the start-up migration sets the flag.
        rg("hw-old-bucket", "Old bucket", group_type="BUCKET", connector="S3", connectorId=APP, webUrl=BUCKET_LINK + "-old"),
        *files,
    ]
    edges = [
        *principal_edges,
        user_app(USER_U, APP), user_app(USER_V, APP),
        nr(APP, "hw-bucket"), ip("hw-bucket", APP), perm(GROUP_G, "hw-bucket", grant_type="GROUP"),
        nr(APP, "hw-old-bucket"), ip("hw-old-bucket", APP), perm(GROUP_G, "hw-old-bucket", grant_type="GROUP"),
        *[e for f in files for e in (nr("hw-bucket", f["id"]), ip(f["id"], "hw-bucket"), bt(f["id"], "hw-bucket"))],
        nr("hw-shown", "hw-hidden", "RELATED"),
    ]
    return nodes, edges


@pytest.fixture(scope="module")
async def links_graph(neo4j_provider, arango_provider, neo4j_settings, arango_settings) -> None:
    nodes, edges = _graph()
    await load_into_neo4j(neo4j_settings, nodes, edges)
    await load_into_arango(arango_settings, *arango_shape(nodes, edges))


@pytest.fixture(params=["neo4j", "arango"])
def provider(request: pytest.FixtureRequest) -> object:
    return request.getfixturevalue(f"{request.param}_provider")


async def test_a_listing_row_leaves_out_a_hidden_link_and_keeps_a_shown_one(links_graph, provider: object) -> None:
    access = await provider.get_knowledge_hub_access_v3(user_key=USER_U, org_id=ORG)
    page = await provider.get_knowledge_hub_connector_page_v3(
        app_id=APP, org_id=ORG, grantee_ids=access["grantee_ids"], gated_app_ids=access["gated_app_ids"],
        grants_by_connector=access["by_connector"], limit=100, flatten=False, sort_field="name", sort_dir="ASC",
        include_total=True, start_id="hw-bucket", start_type="recordGroup",
    )
    rows = {row["id"]: row for row in page["rows"]}
    assert rows["hw-hidden"]["webUrl"] is None
    assert rows["hw-shown"]["webUrl"] == SHOWN_LINK


async def test_an_opened_node_leaves_out_a_hidden_link_and_keeps_a_shown_one(links_graph, provider: object) -> None:
    hidden = await provider.get_knowledge_hub_node_access("hw-hidden", USER_U, ORG, [])
    shown = await provider.get_knowledge_hub_node_access("hw-shown", USER_U, ORG, [])
    assert hidden is not None and hidden["webUrl"] is None
    assert shown is not None and shown["webUrl"] == SHOWN_LINK


async def test_a_linked_record_leaves_out_a_hidden_link_and_keeps_a_shown_one(links_graph, provider: object) -> None:
    from_shown = await provider.get_linked_records("hw-shown", ORG, USER_U, ["RELATED"])
    from_hidden = await provider.get_linked_records("hw-hidden", ORG, USER_U, ["RELATED"])
    assert [(r["id"], r["webUrl"]) for r in from_shown] == [("hw-hidden", None)]
    assert [(r["id"], r["webUrl"]) for r in from_hidden] == [("hw-shown", SHOWN_LINK)]


async def test_named_nodes_listed_as_rows_leave_out_a_hidden_link_and_keep_a_shown_one(links_graph, provider: object) -> None:
    """The rows a selection or a connection names (``readable_named_nodes`` → ``named_node_items``)."""
    named = await readable_named_nodes(provider, USER_U, ORG, {"records": ["hw-hidden", "hw-shown"]}, [])
    service = KnowledgeHubService(logger=logging.getLogger("kh-hidden-weburl"), graph_provider=provider)
    with patch.object(service, "_resolve_user", AsyncMock(return_value=None)):
        items = {item.id: item for item in await service.named_node_items(USER_U, ORG, named)}
    assert items["hw-hidden"].webUrl is None
    assert items["hw-shown"].webUrl == SHOWN_LINK


async def test_neo4j_hides_a_link_whose_setting_is_neither_absent_nor_false(links_graph, neo4j_provider: object) -> None:
    """The rule every store keeps: a link is shown only when hideWeburl is absent or false."""
    await neo4j_provider.client.execute_query("MATCH (n:Record {id: 'hw-shown'}) SET n.hideWeburl = 'yes'")
    try:
        opened = await neo4j_provider.get_knowledge_hub_node_access("hw-shown", USER_U, ORG, [])
        linked = await neo4j_provider.get_linked_records("hw-hidden", ORG, USER_U, ["RELATED"])
    finally:
        await neo4j_provider.client.execute_query("MATCH (n:Record {id: 'hw-shown'}) SET n.hideWeburl = false")
    assert opened is not None and opened["webUrl"] is None
    assert [(r["id"], r["webUrl"]) for r in linked] == [("hw-shown", None)]


async def test_arango_refuses_to_store_a_setting_that_is_not_a_boolean(links_graph, arango_provider: object) -> None:
    """The record schema keeps hideWeburl boolean on ArangoDB, so no other value reaches its listing."""
    with pytest.raises(Exception, match="(?i)schema"):
        await arango_provider.http_client.execute_aql(
            "FOR r IN records FILTER r._key == 'hw-shown' UPDATE r WITH {hideWeburl: 'yes'} IN records", {},
        )


async def test_a_bucket_group_leaves_out_its_hidden_link_when_listed_and_opened(links_graph, provider: object) -> None:
    access = await provider.get_knowledge_hub_access_v3(user_key=USER_U, org_id=ORG)
    page = await provider.get_knowledge_hub_connector_page_v3(
        app_id=APP, org_id=ORG, grantee_ids=access["grantee_ids"], gated_app_ids=access["gated_app_ids"],
        grants_by_connector=access["by_connector"], limit=100, flatten=False, sort_field="name", sort_dir="ASC",
        include_total=True, start_id=APP, start_type="app",
    )
    opened = await provider.get_knowledge_hub_node_access("hw-bucket", USER_U, ORG, [])
    rows = {row["id"]: row for row in page["rows"]}
    assert "hw-bucket" in rows and rows["hw-bucket"]["webUrl"] is None
    assert opened is not None and opened["webUrl"] is None


class _Config:
    def __init__(self) -> None:
        self.values: dict = {}

    async def get_config(self, key: str, *args: object, **kwargs: object) -> object:
        return self.values.get(key)

    async def set_config(self, key: str, value: object) -> bool:
        self.values[key] = value
        return True


async def test_the_start_up_migration_hides_the_link_of_a_bucket_group_written_before(
    links_graph, provider: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = await provider.get_knowledge_hub_node_access("hw-old-bucket", USER_U, ORG, [])
    assert before is not None and before["webUrl"] == BUCKET_LINK + "-old"
    monkeypatch.setattr(provider, "get_all_orgs", AsyncMock(return_value=[{"_key": ORG}]))

    result = await run_bucket_group_link_migration(_Config(), provider, logging.getLogger("bucket-link"))

    after = await provider.get_knowledge_hub_node_access("hw-old-bucket", USER_U, ORG, [])
    assert result["success"] is True and result["updated"] >= 1
    assert after is not None and after["webUrl"] is None
