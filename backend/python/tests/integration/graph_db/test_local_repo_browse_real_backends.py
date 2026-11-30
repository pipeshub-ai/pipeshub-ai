"""The local repository browse migration on a real Neo4j and a real ArangoDB (the PostgreSQL case is in postgres/test_local_repo_browse.py).

A repository group written before a sync marked it as carrying access only becomes one, and a code file with no folder above it is listed under
the root group, with no record rewritten; a second run changes nothing. Without the migration neither backend has the flag or the edges.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.migrations.local_repo_browse_migration import migrate_org
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

from .local_repo_browse_support import (
    GROUPS,
    HIERARCHY,
    MEMBER,
    NESTED_TOP,
    REPO,
    ROOT,
    TOP,
    Published,
    assert_migration,
    purge,
    record,
    seed,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("local-repo-browse-it")


@pytest.fixture(params=["neo4j", "arango"])
async def provider(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[object]:
    # a hand-built graph, not the payloads the application writes
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")
    try:
        graph = (await connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
                 else await connect_arango(logger, "local_repo_browse_it"))
    except pytest.skip.Exception:
        raise
    except Exception as exc:
        backend_unavailable(request.param, exc)
    yield graph
    await purge(graph)
    await graph.disconnect()


@pytest.mark.parametrize("synced_first", [False, True], ids=["as-written-by-the-old-sync", "after-a-new-sync"])
@pytest.mark.parametrize("page_size", [None, 1], ids=["page-from-the-store-budget", "page-of-one"])
async def test_the_migration_hides_the_repository_group_and_lists_the_top_files_once(provider: object, page_size: int | None, synced_first: bool) -> None:
    org = f"rb-org-{uuid.uuid4().hex[:8]}"
    await seed(provider, org)
    await assert_migration(provider, org, logger, page_size=page_size, synced_first=synced_first)


@pytest.mark.parametrize("page_size", [None, 1], ids=["page-from-the-store-budget", "page-of-one"])
async def test_two_backfills_at_once_write_each_edge_once(provider: object, page_size: int | None) -> None:
    """Two connector replicas start together and both run the backfill for the org: one membership edge and one hierarchy edge from
    the root group to each top-level file (a second hierarchy edge lists the file twice). A replica that loses a write conflict fails
    its step, which is retried; nothing may be left duplicated."""
    import asyncio

    org = f"rb-org-{uuid.uuid4().hex[:8]}"
    await seed(provider, org)
    published = Published()
    results = await asyncio.gather(
        *(migrate_org(provider, org, logger, page_size=page_size, publish=published) for _ in range(2)), return_exceptions=True,
    )
    errors = [r for r in results if isinstance(r, Exception)]
    members = await provider.get_edges_to_node(f"{GROUPS}/{ROOT}", MEMBER, raise_on_error=True)
    children = await provider.get_edges_from_node(f"{GROUPS}/{ROOT}", HIERARCHY, raise_on_error=True)
    for key in (TOP, NESTED_TOP):
        assert [sum(key in str(e) for e in edges) for edges in (members, children)] == [1, 1], (key, errors)
    # what a failed replica did not finish, the retry does
    again = await migrate_org(provider, org, logger, page_size=page_size, publish=published)
    assert again == {"groups": 2, "listed": 2}
    members = await provider.get_edges_to_node(f"{GROUPS}/{ROOT}", MEMBER, raise_on_error=True)
    assert sum(TOP in str(e) for e in members) == 1


def _race_edges(provider: object, keys: list[str], *, member: bool) -> list[dict]:
    from app.migrations.local_repo_browse_migration import _edges_of

    return _edges_of(provider, [{"_key": k} for k in keys], ROOT, member=member)


@pytest.mark.parametrize("backfill_starts_first", [True, False], ids=["backfill-first", "sync-first"])
async def test_a_sync_and_a_backfill_creating_the_same_edges_at_once_leave_one_of_each(provider: object, backfill_starts_first: bool) -> None:
    """The sync path (``batch_create_edges``, which ``create_record_group_relation`` and the hierarchy writers call) and the backfill
    (``create_edges_if_absent``) race to create each file's membership and hierarchy edge, in either start order. On ArangoDB both
    give a new edge the same key, so the second insert collides on the primary key and is retried; on Neo4j and PostgreSQL the store
    merges. One edge of each kind per file, whichever wins, and an edge that already exists under another key is matched, not doubled."""
    import asyncio

    from app.config.constants.arangodb import CollectionNames

    org = f"rb-org-{uuid.uuid4().hex[:8]}"
    await seed(provider, org)
    keys = [f"rb-race-{i:03d}" for i in range(60)]

    await provider.batch_upsert_nodes([{**record(k, REPO), "orgId": org} for k in keys], CollectionNames.RECORDS.value)
    store = GraphDataStore(logger, provider)

    async def sync_writer() -> None:
        # one statement per file in one transaction, as a sync writes a record (a stream transaction does not see the other writer's
        # uncommitted insert, so both writers can miss the same absent edge)
        async with store.transaction() as tx:
            for member in (True, False):
                collection = CollectionNames.BELONGS_TO.value if member else CollectionNames.NODE_RELATIONS.value
                for key in keys:
                    await tx.batch_create_edges(_race_edges(provider, [key], member=member), collection)
                    await asyncio.sleep(0)

    async def backfill_writer() -> None:
        async with store.transaction() as tx:
            for member in (True, False):
                collection = CollectionNames.BELONGS_TO.value if member else CollectionNames.NODE_RELATIONS.value
                for key in keys:
                    await tx.create_edges_if_absent(_race_edges(provider, [key], member=member), collection)
                    await asyncio.sleep(0)

    async def retried(write: object) -> None:
        # the loser's step fails on the winner's key or write conflict and is retried by the migration framework (after its own delay);
        # once the winner has committed, the retry matches the existing edge by its ends and inserts nothing
        for _ in range(60):
            try:
                await write()
                return
            except Exception:
                await asyncio.sleep(0.25)
        await write()

    first, second = (backfill_writer, sync_writer) if backfill_starts_first else (sync_writer, backfill_writer)
    try:
        await asyncio.gather(retried(first), retried(second))
        members = await provider.get_edges_to_node(f"{GROUPS}/{ROOT}", MEMBER, raise_on_error=True)
        children = await provider.get_edges_from_node(f"{GROUPS}/{ROOT}", HIERARCHY, raise_on_error=True)
        for key in keys:
            assert [sum(f"/{key}" in str(e) or f"'{key}'" in str(e) for e in edges) for edges in (members, children)] == [1, 1], key
    finally:
        await provider.delete_nodes_and_edges(keys, CollectionNames.RECORDS.value)


async def test_an_edge_an_earlier_version_wrote_under_its_own_key_is_matched_not_doubled(provider: object) -> None:
    from app.config.constants.arangodb import CollectionNames

    org = f"rb-org-{uuid.uuid4().hex[:8]}"
    await seed(provider, org)
    legacy = {"_key": "legacy-edge"} if provider.deterministic_edge_key("a/1", "b/2", "k") else {}  # only ArangoDB keys edges
    member = [{**e, **legacy} for e in _race_edges(provider, [TOP], member=True)]
    await provider.batch_create_edges(member, CollectionNames.BELONGS_TO.value)
    await provider.batch_create_edges(_race_edges(provider, [TOP], member=True), CollectionNames.BELONGS_TO.value)  # the sync's next write
    await provider.create_edges_if_absent(_race_edges(provider, [TOP], member=True), CollectionNames.BELONGS_TO.value)  # the backfill's
    members = await provider.get_edges_to_node(f"{GROUPS}/{ROOT}", MEMBER, raise_on_error=True)
    assert sum(f"/{TOP}" in str(e) or f"'{TOP}'" in str(e) for e in members) == 1
