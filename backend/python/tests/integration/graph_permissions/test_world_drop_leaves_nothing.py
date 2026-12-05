"""A graph world is removed with every edge it wrote, as Neo4j's DETACH DELETE does (both graph engines).
"""

from __future__ import annotations

import pytest

from .test_kh_root_one_row_per_app import PREFIX, _Neo4j
from .unstamped_support import store_fixture

pytestmark = pytest.mark.integration

be = store_fixture()


async def test_the_world_leaves_nothing_behind_when_it_is_dropped(be) -> None:
    """``drop`` removes every edge a world wrote (belongsTo and orgAppRelation too), as the Neo4j DETACH DELETE does."""
    await be.drop()
    if isinstance(be, _Neo4j):
        rows = await be.provider.client.execute_query(
            f"MATCH (a)-[r]-() WHERE a.id STARTS WITH '{PREFIX}' RETURN count(r) AS n")
        assert rows[0]["n"] == 0
        return
    from .loaders import EDGE_TARGETS
    for edges in sorted(set(EDGE_TARGETS.values())):
        left = await be._aql(f"FOR e IN @@c FILTER CONTAINS(e._from, '/{PREFIX}') OR CONTAINS(e._to, '/{PREFIX}') RETURN 1", {"@c": edges})
        assert left == [], edges
