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
async def test_the_unscoped_mapping_page_reaches_the_store_inside_a_system_scope(make) -> None:
    provider = make()
    with system("orphan_mapping_unscoped"):
        try:
            assert await provider.get_virtual_record_mappings_page(None, "", 5) is not None
        except MissingOrgContext:
            pytest.fail("the system scope's unscoped read was refused before it reached the store")
        except Exception as exc:
            assert not isinstance(exc, (MissingOrgContext, OrgMismatch))


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [_neo4j, _arango], ids=["neo4j", "arango"])
async def test_the_unscoped_mapping_page_is_still_refused_outside_a_system_scope(make) -> None:
    provider = make()
    with pytest.raises(MissingOrgContext):
        await provider.get_virtual_record_mappings_page(None, "", 5)
    with for_org("org-1", job="t"), pytest.raises(OrgMismatch):
        await provider.get_virtual_record_mappings_page("org-2", "", 5)


# ---- the marker relaxes org isolation: what it lets through is pinned --------------------------------------------------------------------------


def _postgres():  # noqa: ANN202
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    return object.__new__(PostgresGraphProvider)


STORES = {"neo4j": _neo4j, "arango": _arango, "postgres": _postgres}


@pytest.mark.asyncio
async def test_postgres_reaches_its_own_refusal_of_a_cross_org_read_not_the_org_check() -> None:
    from app.core.org_context import SystemContextNotAllowed

    provider = _postgres()
    with system("orphan_mapping_unscoped"), pytest.raises(SystemContextNotAllowed):
        await provider.get_virtual_record_mappings_page(None, "", 5)
    with pytest.raises(MissingOrgContext):
        await provider.get_virtual_record_mappings_page(None, "", 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("store", sorted(STORES))
@pytest.mark.parametrize("org", ["org-1", ""])
async def test_only_none_is_let_through_inside_a_system_scope(store: str, org: str) -> None:
    """An explicit org (or an empty one) inside ``system(...)`` is checked like any other: the system scope has no org, so it is refused."""
    provider = STORES[store]()
    with system("orphan_mapping_unscoped"), pytest.raises((MissingOrgContext, OrgMismatch)):
        await provider.get_virtual_record_mappings_page(org, "", 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("store", sorted(STORES))
async def test_a_job_or_request_scope_with_no_org_is_still_refused(store: str) -> None:
    """A caller that is not in a system scope gets no unscoped read, whatever scope it is in."""
    provider = STORES[store]()
    with for_org("org-1", job="t"), pytest.raises(MissingOrgContext):
        await provider.get_virtual_record_mappings_page(None, "", 5)
    with pytest.raises(MissingOrgContext):
        await provider.get_virtual_record_mappings_page(None, "", 5)


def test_every_method_marked_system_unscoped_is_listed_here_so_that_a_new_use_is_reviewed() -> None:
    """The marker lets an unscoped read through from a system scope. A new use is a decision about org isolation: add it to this list in the
    change that adds it, with the reason, and have it reviewed."""
    import re
    from pathlib import Path

    app = Path(__file__).resolve().parents[3] / "app"
    found: set[tuple[str, str]] = set()
    pattern = re.compile(r"^\s*@system_unscoped\s*\n(?:\s*@\w[^\n]*\n)*\s*(?:async\s+)?def\s+(\w+)", re.M)
    for path in app.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "system_unscoped" not in text:
            continue
        found.update((path.relative_to(app).as_posix(), m.group(1)) for m in pattern.finditer(text))
    assert found == {
        # the orphan-mapping cleanup's unscoped slice (indexing_main._clean_mappings_without_org): the page of mappings that name no org
        ("services/graph_db/neo4j/neo4j_provider.py", "get_virtual_record_mappings_page"),
        ("services/graph_db/arango/arango_http_provider.py", "get_virtual_record_mappings_page"),
        ("services/graph_db/postgres/records.py", "get_virtual_record_mappings_page"),
    }
