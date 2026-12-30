"""A deal's header lists the products its reader can open, on Neo4j and ArangoDB. PostgreSQL:
``tests/integration/graph_db/postgres/test_deal_products_pg.py``, with the same deal and readers.

  dp-app
    -> dp-deals      granted to ALL, SOME and NONE   -> dp-deal
    -> dp-products   granted to ALL and SOME         -> dp-crane
    -> dp-special    granted to ALL                  -> dp-winch

``dp-foreign`` is a record of another organization with a line on the deal.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.utils.chat_helpers import get_record
from tests.integration.graph_permissions.fixture_graph import (
    ORG,
    TS,
    _node,
    app,
    bt,
    nr,
    perm,
    rec,
    rg,
    user_app,
)
from tests.integration.graph_permissions.loaders import (
    arango_shape,
    load_into_arango,
    load_into_neo4j,
)

pytestmark = pytest.mark.integration

APP, DEAL = "dp-app", "dp-deal"
LISTED = {"dp-crane": "Alpha crane", "dp-winch": "Beta winch", "dp-foreign": "Delta foreign"}
READERS = {"dp-all": {"dp-crane", "dp-winch"}, "dp-some": {"dp-crane"}, "dp-none": set()}
GROUPS = {"dp-deals": ("dp-all", "dp-some", "dp-none"), "dp-products": ("dp-all", "dp-some"), "dp-special": ("dp-all",)}


def sold_in_edges() -> list[dict[str, Any]]:
    return [
        {"from_id": pid, "from_collection": "records", "to_id": DEAL, "to_collection": "records", "quantities": [i + 2],
         "unitPrices": [100.5 + i], "totalPrices": [900.25 + i], "isDeletedFlags": [False],
         "createdAtTimestamp": TS, "updatedAtTimestamp": TS}
        for i, pid in enumerate(LISTED)
    ]


async def header(provider: Any, user_id: str | None, org_id: str) -> str:  # noqa: ANN401
    stored = {"id": DEAL, "semantic_metadata": {}, "block_containers": {"blocks": [], "block_groups": []}}
    blob = MagicMock(
        config_service=MagicMock(get_config=AsyncMock(side_effect=lambda _key, default=None, **_kwargs: default)),
        get_record_from_storage=AsyncMock(return_value=stored),
    )
    row = {"_key": DEAL, "recordName": "Harbour deal", "recordType": "DEAL", "origin": "CONNECTOR", "externalRecordId": "ext-deal",
           "connectorName": "SALESFORCE", "connectorId": APP, "version": 1, "mimeType": "text/markdown"}
    out: dict[str, Any] = {}
    await get_record("vr-deal", out, blob, org_id, {"vr-deal": row}, provider,
                     type_docs={DEAL: {"name": "Harbour deal"}}, user_id=user_id)
    text = out["vr-deal"]["context_metadata"]
    assert "Harbour deal" in text
    return text


def named(text: str) -> set[str]:
    return {pid for pid, name in LISTED.items() if pid in text or name in text}


def _graph() -> tuple[list, list]:
    group = {"group_type": "PROJECT", "connector": "GITHUB", "connectorId": APP, "permissionModel": "RECORD_GROUP_LEVEL"}
    place = {DEAL: "dp-deals", "dp-crane": "dp-products", "dp-winch": "dp-special"}
    nodes = [
        *(_node("User", u, userId=f"{u}-ext", email=f"{u}@example.com", fullName=u, isActive=True) for u in READERS),
        app(APP, "Sales", connector="GITHUB", app_group="GitHub"),
        *(rg(g, g, **group) for g in GROUPS),
        rec(DEAL, "Harbour deal", connector_id=APP),
        *(rec(pid, name, connector_id=APP, **({"orgId": "org-2"} if pid == "dp-foreign" else {})) for pid, name in LISTED.items()),
    ]
    edges = [
        *(user_app(u, APP) for u in READERS),
        *(nr(APP, g) for g in GROUPS),
        *(perm(u, g) for g, users in GROUPS.items() for u in users),
        *(e for r, g in place.items() for e in (nr(g, r), bt(r, g))),
        *(perm(u, "dp-foreign") for u in READERS),
    ]
    return nodes, edges


@pytest.fixture(scope="module")
async def graph(neo4j_provider, arango_provider, neo4j_settings, arango_settings) -> None:
    nodes, edges = _graph()
    await load_into_neo4j(neo4j_settings, nodes, edges)
    await load_into_arango(arango_settings, *arango_shape(nodes, edges))
    for provider in (neo4j_provider, arango_provider):
        assert await provider.batch_create_edges(sold_in_edges(), collection="soldIn")


@pytest.fixture(params=["neo4j", "arango"])
def provider(request: pytest.FixtureRequest) -> object:
    return request.getfixturevalue(f"{request.param}_provider")


@pytest.mark.parametrize("user", READERS)
async def test_the_header_lists_the_products_this_reader_can_open(graph, provider, user: str) -> None:
    edges = await provider.get_edges_to_node(node_id=f"records/{DEAL}", edge_collection="soldIn")
    assert len(edges) == len(LISTED), "the deal has a line for each product"
    text = await header(provider, f"{user}-ext", ORG)
    assert named(text) == READERS[user]
    assert ("100.5" in text) is ("dp-crane" in READERS[user])
    assert "102.5" not in text


async def test_without_a_reader_no_product_is_listed(graph, provider) -> None:
    assert named(await header(provider, None, ORG)) == set()
    assert named(await header(provider, "dp-all-ext", "org-2")) == set()
