"""The orphan sweep (delete_orphan_nodes) on Neo4j, ArangoDB and PostgreSQL: which nodes of a page go, and that dry-run deletes nothing."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org
from app.services.graph_db.common.orphan_nodes import pick_orphans

ORG = "org-1"
OLD = 1_000
CUTOFF = 5_000
NOW = 10_000
CATEGORIES = CollectionNames.CATEGORIES.value
USERS = CollectionNames.USERS.value
PEOPLE = CollectionNames.PEOPLE.value
ORGS = CollectionNames.ORGS.value


def _row(key: str, **fields: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"id": key, "blocking": 0, "isMergeWinner": False, "createdAtTimestamp": OLD, **fields}


class _Backend:
    """A provider whose page read answers ``rows``; records every statement and the deletes it was asked for."""

    def __init__(self, name: str, rows: list[dict[str, Any]]) -> None:
        self.name, self.statements, self.deleted_args = name, [], []
        if name == "neo4j":
            from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

            p = Neo4jProvider.__new__(Neo4jProvider)

            async def execute(query: str, parameters: dict | None = None, **_: Any) -> list:  # noqa: ANN401
                self.statements.append((query, parameters))
                if "DETACH DELETE" in query:
                    self.deleted_args.append(parameters["ids"])
                    return [{"id": i} for i in parameters["ids"]]
                fields = ("createdAtTimestamp", "updatedAtTimestamp", "isActive", "connectorStub", "kind", "isDeleted", "deletedAt", "mergedInto")
                return [{"id": r["id"], "blocking": r["blocking"], "isMergeWinner": r["isMergeWinner"],
                         "fields": {f: r.get(f) for f in fields}} for r in rows]

            p.client = MagicMock()
            p.client.execute_query = execute
        elif name == "arango":
            from app.services.graph_db.arango.arango_http_provider import (
                ArangoHTTPProvider,
            )

            p = ArangoHTTPProvider.__new__(ArangoHTTPProvider)

            async def execute_aql(query: str, bind_vars: dict | None = None, **_: Any) -> list:  # noqa: ANN401
                self.statements.append((query, bind_vars))
                if "REMOVE n IN" in query:
                    self.deleted_args.append(bind_vars["ids"])
                    return list(bind_vars["ids"])
                if "REMOVE e IN" in query:
                    return []
                return [dict(r) for r in rows]

            p.http_client = MagicMock()
            p.http_client.execute_aql = execute_aql
        else:
            from app.services.graph_db.postgres.provider import PostgresGraphProvider

            p = PostgresGraphProvider.__new__(PostgresGraphProvider)

            async def drows(sql: str, *args: Any, **_: Any) -> list:  # noqa: ANN401
                self.statements.append((sql, args))
                return [{"id": r["id"], "blocking": r["blocking"], "winner": r["isMergeWinner"],
                         "doc": {k: v for k, v in r.items() if k not in ("id", "blocking", "isMergeWinner")}} for r in rows]

            outer = self

            class _Tx:
                async def fetch(self, sql: str, *args: Any) -> list:  # noqa: ANN401
                    outer.statements.append((sql, args))
                    outer.deleted_args.append(args[2])
                    return [{"id": i} for i in args[2]]

                async def fetchval(self, sql: str, *args: Any) -> int:  # noqa: ANN401
                    return 0

            async def q(fn: Any, transaction: str | None, **_: Any) -> Any:  # noqa: ANN401
                return await fn(_Tx())

            p._drows = drows
            p._q = q
        p._delete_unlinked_taxonomy_nodes = AsyncMock(return_value=1)
        p.get_existing_keys = AsyncMock(return_value=set())
        self.provider = p

    async def sweep(self, collection: str, *, dry_run: bool = False, legacy: bool = False, limit: int = 10) -> dict:
        with for_org(ORG, job="test"):
            return await self.provider.delete_orphan_nodes(
                ORG, collection, older_than_ms=CUTOFF, after_key=None, limit=limit, dry_run=dry_run,
                include_legacy_stub_users=legacy,
            )


BACKENDS = ["neo4j", "arango", "postgres"]


@pytest.fixture(autouse=True)
def _pg_taxonomy_reaper(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    reaper = AsyncMock(return_value=1)
    monkeypatch.setattr("app.services.graph_db.postgres.delete._remove_unlinked_labels", reaper)
    return reaper


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_taxonomy_orphan_older_than_cutoff_deleted(backend: str, _pg_taxonomy_reaper: AsyncMock) -> None:
    b = _Backend(backend, [_row("c1")])
    page = await b.sweep(CATEGORIES)
    assert page["deleted"] == ["c1"] and page["examined"] == 1 and page["next_key"] is None
    if backend == "postgres":
        _pg_taxonomy_reaper.assert_awaited_once()
    else:
        b.provider._delete_unlinked_taxonomy_nodes.assert_awaited_once_with(ORG, {CATEGORIES: ["c1"]})


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_dry_run_deletes_nothing(backend: str, _pg_taxonomy_reaper: AsyncMock) -> None:
    for coll in (CATEGORIES, PEOPLE):
        b = _Backend(backend, [_row("n1")])
        page = await b.sweep(coll, dry_run=True)
        assert page["deleted"] == ["n1"]
        assert b.deleted_args == []
        b.provider._delete_unlinked_taxonomy_nodes.assert_not_awaited()
    _pg_taxonomy_reaper.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_node_with_edge_kept_and_recent_node_kept(backend: str) -> None:
    b = _Backend(backend, [_row("linked", blocking=1), _row("fresh", createdAtTimestamp=NOW), _row("orphan")])
    page = await b.sweep(PEOPLE)
    assert page["deleted"] == ["orphan"]
    assert b.deleted_args == [["orphan"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_real_org_never_candidate(backend: str) -> None:
    b = _Backend(backend, [])
    await b.sweep(ORGS)
    page_statement = b.statements[0][0]
    assert "isExternal" in page_statement and "parentOrgId" in page_statement


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_stub_user_requires_marker_unless_legacy(backend: str) -> None:
    rows = [
        _row("stub", isActive=False, connectorStub=True),
        _row("legacy", isActive=False),
        _row("person", isActive=False, kind="human"),
        _row("claimed", isActive=False, connectorStub=False),
        _row("active", isActive=True, connectorStub=True),
        _row("deleted", isActive=False, connectorStub=True, isDeleted=True),
    ]
    b = _Backend(backend, rows)
    page = await b.sweep(USERS)
    assert page["deleted"] == ["stub"] and page["legacy_candidates"] == 1
    b = _Backend(backend, rows)
    page = await b.sweep(USERS, legacy=True)
    assert page["deleted"] == ["stub", "legacy"] and page["legacy_candidates"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_full_page_names_next_key(backend: str) -> None:
    b = _Backend(backend, [_row("a", blocking=1), _row("b", blocking=1)])
    page = await b.sweep(PEOPLE, limit=2)
    assert page["next_key"] == "b" and page["deleted"] == []


def test_pick_orphans_skips_merge_losers_winners_and_untimed_nodes() -> None:
    rows = [
        _row("loser", mergedInto="w"), _row("winner", isMergeWinner=True),
        {"id": "untimed", "blocking": 0}, _row("updated-late", updatedAtTimestamp=NOW), _row("ok"),
    ]
    assert pick_orphans(CATEGORIES, rows, CUTOFF, include_legacy_stub_users=False) == (["ok"], 0)


def test_unknown_collection_is_refused() -> None:
    from app.services.graph_db.common.orphan_nodes import check_orphan_collection

    with pytest.raises(ValueError, match="records"):
        check_orphan_collection(CollectionNames.RECORDS.value)
