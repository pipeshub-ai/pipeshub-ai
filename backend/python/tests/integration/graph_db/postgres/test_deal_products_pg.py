"""A deal's header lists the products its reader can open, on PostgreSQL: the deal and the readers of
``tests/integration/graph_permissions/test_deal_products.py``.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import pytest

from tests.integration.graph_permissions.test_deal_products import (
    DEAL,
    GROUPS,
    LISTED,
    READERS,
    header,
    named,
    sold_in_edges,
)

from .test_access import APP, World, rec
from .test_access import w as w  # the fixture

pytestmark = pytest.mark.integration


@pytest.fixture
async def deal(w: World) -> World:
    await w.nodes("users", *({"_key": u, "userId": f"{u}-ext", "email": f"{u}@example.com"} for u in READERS))
    await w.nodes("recordGroups", *({"_key": g, "groupName": g, "connectorId": APP, "permissionModel": "RECORD_GROUP_LEVEL"} for g in GROUPS))
    await w.nodes("records", rec(DEAL), *(rec(pid, recordName=name) for pid, name in LISTED.items() if pid != "dp-foreign"))
    for group, users in GROUPS.items():
        await w.child(("apps", APP), ("recordGroups", group), inherits=False)
        for user in users:
            await w.edge("permission", ("users", user), ("recordGroups", group), type="USER", role="READER")
    for user in READERS:
        await w.edge("userAppRelation", ("users", user), ("apps", APP))
    for record, group in {DEAL: "dp-deals", "dp-crane": "dp-products", "dp-winch": "dp-special"}.items():
        await w.child(("recordGroups", group), ("records", record), inherits=False)
        await w.edge("belongsTo", ("records", record), ("recordGroups", group))
    await w.p.batch_create_edges(sold_in_edges(), "soldIn")
    return w


@pytest.mark.parametrize("user", READERS)
async def test_the_header_lists_the_products_this_reader_can_open(deal: World, user: str) -> None:
    edges = await deal.p.get_edges_to_node(node_id=f"records/{DEAL}", edge_collection="soldIn")
    assert {"dp-crane", "dp-winch"} <= {e["from_id"] for e in edges}
    assert named(await header(deal.p, f"{user}-ext", deal.org)) == READERS[user]


async def test_without_a_reader_no_product_is_listed(deal: World) -> None:
    assert named(await header(deal.p, None, deal.org)) == set()
