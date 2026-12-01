"""A record that hides its source link (``hideWeburl``) is listed, opened and linked in the knowledge hub without it on
Neo4j and ArangoDB; a record that shows it keeps it. The same tree on PostgreSQL:
``tests/integration/graph_db/postgres/test_kh_hidden_weburl.py``."""

from __future__ import annotations

from typing import Any

import pytest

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
FILE = {"record_type": "FILE", "connector_id": APP, "mimeType": "application/pdf"}


def _graph() -> tuple[list, list]:
    principal_nodes, principal_edges = _principals()
    files = [
        rec("hw-hidden", "Hidden", webUrl=HIDDEN_LINK, hideWeburl=True, **FILE),
        rec("hw-shown", "Shown", webUrl=SHOWN_LINK, hideWeburl=False, **FILE),
    ]
    nodes = [
        *principal_nodes,
        app(APP, "Bucket", connector="S3", app_group="Amazon"),
        rg("hw-bucket", "Bucket", group_type="BUCKET", connector="S3", connectorId=APP),
        *files,
    ]
    edges = [
        *principal_edges,
        user_app(USER_U, APP), user_app(USER_V, APP),
        nr(APP, "hw-bucket"), ip("hw-bucket", APP), perm(GROUP_G, "hw-bucket", grant_type="GROUP"),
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


async def test_a_listing_row_leaves_out_a_hidden_link_and_keeps_a_shown_one(links_graph, provider: Any) -> None:  # noqa: ANN401
    access = await provider.get_knowledge_hub_access_v3(user_key=USER_U, org_id=ORG)
    page = await provider.get_knowledge_hub_connector_page_v3(
        app_id=APP, org_id=ORG, grantee_ids=access["grantee_ids"], gated_app_ids=access["gated_app_ids"],
        grants_by_connector=access["by_connector"], limit=100, flatten=False, sort_field="name", sort_dir="ASC",
        include_total=True, start_id="hw-bucket", start_type="recordGroup",
    )
    rows = {row["id"]: row for row in page["rows"]}
    assert rows["hw-hidden"]["webUrl"] is None
    assert rows["hw-shown"]["webUrl"] == SHOWN_LINK


async def test_an_opened_node_leaves_out_a_hidden_link_and_keeps_a_shown_one(links_graph, provider: Any) -> None:  # noqa: ANN401
    hidden = await provider.get_knowledge_hub_node_access("hw-hidden", USER_U, ORG, [])
    shown = await provider.get_knowledge_hub_node_access("hw-shown", USER_U, ORG, [])
    assert hidden is not None and hidden["webUrl"] is None
    assert shown is not None and shown["webUrl"] == SHOWN_LINK


async def test_a_linked_record_leaves_out_a_hidden_link_and_keeps_a_shown_one(links_graph, provider: Any) -> None:  # noqa: ANN401
    from_shown = await provider.get_linked_records("hw-shown", ORG, USER_U, ["RELATED"])
    from_hidden = await provider.get_linked_records("hw-hidden", ORG, USER_U, ["RELATED"])
    assert [(r["id"], r["webUrl"]) for r in from_shown] == [("hw-hidden", None)]
    assert [(r["id"], r["webUrl"]) for r in from_hidden] == [("hw-shown", SHOWN_LINK)]
