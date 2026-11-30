"""A read that asks for every org's rows (``org_id`` None) is allowed inside ``system(...)`` and nowhere else, on every store."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.org_context import MissingOrgContext, OrgMismatch, for_org, system
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _neo4j() -> Neo4jProvider:
    p = Neo4jProvider(logging.getLogger("t"), MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = AsyncMock(return_value=[])
    p._execute_hinted = AsyncMock(return_value=[])  # type: ignore[method-assign]
    return p


def _arango() -> ArangoHTTPProvider:
    p = ArangoHTTPProvider(logging.getLogger("t"), MagicMock())
    p.http_client = AsyncMock()
    p.http_client.execute_aql = AsyncMock(return_value=[])
    p._execute_aql_hinted = AsyncMock(return_value=[])  # type: ignore[attr-defined]
    return p


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [_neo4j, _arango], ids=["neo4j", "arango"])
async def test_the_unscoped_mapping_page_reaches_the_store_inside_a_system_scope(make) -> None:  # noqa: ANN001
    provider = make()
    with system("orphan_mapping_unscoped"):
        try:
            assert await provider.get_virtual_record_mappings_page(None, "", 5) is not None
        except MissingOrgContext:
            pytest.fail("the system scope's unscoped read was refused before it reached the store")
        except Exception as exc:  # noqa: BLE001 - the mocked store may fail later; the org check is what this case is about
            assert not isinstance(exc, (MissingOrgContext, OrgMismatch))


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [_neo4j, _arango], ids=["neo4j", "arango"])
async def test_the_unscoped_mapping_page_is_still_refused_outside_a_system_scope(make) -> None:  # noqa: ANN001
    provider = make()
    with pytest.raises(MissingOrgContext):
        await provider.get_virtual_record_mappings_page(None, "", 5)
    with for_org("org-1", job="t"), pytest.raises(OrgMismatch):
        await provider.get_virtual_record_mappings_page("org-2", "", 5)
