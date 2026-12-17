"""A flat page read without a total is cut from the sorted list, never by ``LIMIT``.

``ORDER BY ... LIMIT`` is planned as a Top operator, which on a connector of tens of thousands of rows ran past Neo4j's per-query memory cap
(every cursor page of a 32k-record connector failed). The sorted rows are collected and cut as a list, as the counted first page does.
"""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.org_context import OrgContext, bind
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

AFTER = {"nullRank": 0, "sortKey": "file-00100", "id": "x"}


async def _statement(sort_field: str, sort_dir: str, **kw) -> str:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = AsyncMock()
    provider.client.execute_query = AsyncMock(return_value=[])
    provider._kh_listing_state_ready = AsyncMock(return_value=True)
    provider._kh_scope_mode = AsyncMock(return_value="off")
    with bind(OrgContext(org_id="org1", user_id="u1", kind="user", source="jwt", request_id="r")):
        await provider.get_knowledge_hub_connector_page_v3(
            "app1", "org1", ["uk1"], ["app1"], None, limit=200, flatten=True,
            sort_field=sort_field, sort_dir=sort_dir, filters={"node_types": ["record"]}, **kw,
        )
    return max((c.args[0] for c in provider.client.execute_query.await_args_list), key=len)


@pytest.mark.asyncio
@pytest.mark.parametrize("field,direction", [("name", "ASC"), ("updatedAt", "DESC"), ("name", "DESC")])
@pytest.mark.parametrize("kw", [{"include_total": False, "after": AFTER}, {"include_total": False}, {"include_total": True}])
async def test_no_page_statement_ends_a_sort_with_limit(field: str, direction: str, kw: dict) -> None:
    statement = await _statement(field, direction, **kw)

    assert "ORDER BY" in statement
    # no LIMIT on the node stream (the page's own lookups below use none either): the page is cut from the collected list
    assert not re.search(r"ORDER BY[^\n]*\n\s*LIMIT \$kh_limit", statement)
    assert "rows[0..$kh_limit]" in statement
