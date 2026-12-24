"""A record that hides its source link (``hideWeburl``) is listed, opened and linked in the knowledge hub without it on PostgreSQL;
a record that shows it keeps it. The same tree on Neo4j and ArangoDB: ``tests/integration/graph_permissions/test_provider_v3_hidden_weburl.py``.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest

from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.modules.retrieval.selection_scope import readable_named_nodes
from app.services.graph_db.postgres.provider import PostgresGraphProvider

from .pg_support import new_org
from .test_kg_derivation import ctx, edge
from .test_kg_read import flip

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

HIDDEN_LINK = "https://console.example.com/bucket/hidden.pdf"
SHOWN_LINK = "https://drive.example.com/shown.pdf"
ODD_LINK = "https://console.example.com/bucket/odd.pdf"
BUCKET_LINK = "https://console.example.com/bucket"
RECORDS = ("hidden", "shown", "odd")


async def _seed(p: PostgresGraphProvider, db: object, org: str) -> None:
    def record(key: str, link: str, **kw: object) -> dict:
        # Records of the S3 app, named as its connector writes them (the link rule checks the name against the app).
        return {"_key": key, "recordName": key, "connectorId": "app1", "connectorName": "S3", "orgId": org, "recordType": "FILE",
                "origin": "CONNECTOR",
                "mimeType": "application/pdf", "webUrl": link, **kw}

    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Bucket", "type": "S3", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "G", "connectorId": "app1", "orgId": org, "accessRule": "OPEN",
                                     "permissionModel": "RECORD_LEVEL", "webUrl": BUCKET_LINK, "hideWeburl": True}], "recordGroups")
        # "odd" stores a value that is neither absent nor false: it hides the link too.
        await p.batch_upsert_nodes([record("hidden", HIDDEN_LINK, hideWeburl=True), record("shown", SHOWN_LINK, hideWeburl=False),
                                    record("odd", ODD_LINK, hideWeburl="yes")], "records")
        await p.batch_create_edges([edge(r, "records", "g1", "recordGroups") for r in RECORDS], "belongsTo")
        await p.batch_create_edges([edge("shown", "records", "hidden", "records", relationshipType="RELATED")], "recordLinks")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", r, "records", type="USER", role="READER") for r in RECORDS], "permission")
        await p.batch_create_edges([edge("u1", "users", "g1", "recordGroups", type="USER", role="READER")], "permission")
    await flip(db, org)


@pytest.fixture
async def world(pg_db) -> tuple[PostgresGraphProvider, str]:
    p, org = PostgresGraphProvider(logging.getLogger("kh-hidden-weburl"), pg_db), new_org()
    await _seed(p, pg_db, org)
    return p, org


async def test_a_listing_row_leaves_out_a_hidden_link_and_keeps_a_shown_one(world) -> None:
    p, org = world
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(
            app_id="app1", org_id=org, grantee_ids=["u1"], gated_app_ids=["app1"], granted_ids=list(RECORDS), limit=10)
    rows = {r["id"]: r for r in page["rows"]}
    assert rows["hidden"]["webUrl"] is None
    assert rows["odd"]["webUrl"] is None
    assert rows["shown"]["webUrl"] == SHOWN_LINK


async def test_a_listing_row_carries_the_records_hide_flag_name_and_app(world) -> None:
    """The service decides a row's link from the row (``answered_link``): the hide flag, the record's own source name
    and its app travel with it, so a store that nulled no link would still give none for a record that hides it."""
    p, org = world
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(
            app_id="app1", org_id=org, grantee_ids=["u1"], gated_app_ids=["app1"], granted_ids=list(RECORDS), limit=10)
    rows = {r["id"]: r for r in page["rows"]}
    assert (rows["hidden"]["hideWeburl"], rows["shown"]["hideWeburl"], rows["odd"]["hideWeburl"]) == (True, False, "yes")
    assert {(r["connectorName"], r["connectorId"]) for r in rows.values()} == {("S3", "app1")}


async def test_an_opened_node_leaves_out_a_hidden_link_and_keeps_a_shown_one(world) -> None:
    p, org = world
    with ctx(org):
        hidden = await p.get_knowledge_hub_node_access("hidden", "u1", org, [])
        shown = await p.get_knowledge_hub_node_access("shown", "u1", org, [])
        odd = await p.get_knowledge_hub_node_access("odd", "u1", org, [])
    assert hidden is not None and hidden["webUrl"] is None
    assert odd is not None and odd["webUrl"] is None
    assert shown is not None and shown["webUrl"] == SHOWN_LINK


async def test_a_linked_record_leaves_out_a_hidden_link_and_keeps_a_shown_one(world) -> None:
    p, org = world
    with ctx(org):
        from_shown = await p.get_linked_records("shown", org, "u1", ["RELATED"])
        from_hidden = await p.get_linked_records("hidden", org, "u1", ["RELATED"])
    assert [(r["id"], r["webUrl"]) for r in from_shown] == [("hidden", None)]
    assert [(r["id"], r["webUrl"]) for r in from_hidden] == [("shown", SHOWN_LINK)]


async def test_named_nodes_listed_as_rows_leave_out_a_hidden_link_and_keep_a_shown_one(world) -> None:
    """The rows a selection or a connection names (``readable_named_nodes`` → ``named_node_items``)."""
    p, org = world
    with ctx(org):
        named = await readable_named_nodes(p, "u1", org, {"records": list(RECORDS)}, [])
        service = KnowledgeHubService(logger=logging.getLogger("kh-hidden-weburl"), graph_provider=p)
        with patch.object(service, "_resolve_user", AsyncMock(return_value=None)):
            items = {item.id: item for item in await service.named_node_items("u1", org, named)}
    assert items["hidden"].webUrl is None and items["odd"].webUrl is None
    assert items["shown"].webUrl == SHOWN_LINK


async def test_a_bucket_group_leaves_out_its_hidden_link_when_listed_and_opened(world) -> None:
    p, org = world
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(
            app_id="app1", org_id=org, grantee_ids=["u1"], gated_app_ids=["app1"], granted_ids=["g1", *RECORDS], limit=10, flatten=False)
        opened = await p.get_knowledge_hub_node_access("g1", "u1", org, [])
        named = await readable_named_nodes(p, "u1", org, {"recordGroups": ["g1"]}, [])
    rows = {r["id"]: r for r in page["rows"]}
    assert "g1" in rows and rows["g1"]["webUrl"] is None
    assert opened is not None and opened["webUrl"] is None
    assert [(n.id, n.doc.get("webUrl"), bool(n.doc.get("hideWeburl"))) for n in named] == [("g1", BUCKET_LINK, True)]
