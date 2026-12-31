"""CG34: a branch diff's pointer on a real store: publish, read back, swap by compare-and-set, lose a race, remove.

The document goes to an in-memory blob store (the storage service is not what this checks); the pointer is a sync
point on Neo4j or ArangoDB, written and compared by the store's own statements. PostgreSQL runs the same sync-point
API (``postgres/test_records.py`` pins it); this file's PostgreSQL case is owed with slice 2 (inferred to pass).
Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org
from app.modules.code_graph.branch_diff import (
    BranchDiff,
    DiffFile,
    DiffHeader,
    TooDivergent,
)
from app.modules.code_graph.branch_store import (
    BranchDiffStore,
    PointerMoved,
    pointer_key,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
logger = logging.getLogger("branch-diff-store-it")


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            provider = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
                              else connect_arango(logger, "branch_diff_store_it"))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        if (disconnect := getattr(provider, "disconnect", None)) is not None:
            cleanup.push_async_callback(disconnect)
        yield provider


class _Blobs:
    def __init__(self) -> None:
        self.docs: dict[str, bytes] = {}

    async def save_binary_to_storage(self, org_id, record_id, file_name, extension, content_type, binary_data, *, document_path=None) -> tuple[str | None, int | None]:
        doc = uuid.uuid4().hex
        self.docs[doc] = binary_data
        return doc, len(binary_data)

    async def read_binary_from_storage(self, org_id, document_id, *, version=None, max_bytes=None) -> bytes:
        return self.docs[document_id]

    async def purge_document(self, org_id, document_id) -> int:
        return int(self.docs.pop(document_id, None) is not None)


async def test_a_branch_diff_round_trips_through_its_pointer(graph: IGraphDBProvider) -> None:
    run = uuid.uuid4().hex[:10]
    org, group, branch = f"{run}-org", f"{run}-group", "feat/x"
    header = DiffHeader(org_id=org, connector_id=f"{run}-conn", record_group_id=group, branch=branch, branch_head="h1",
                        merge_base="m", base_commit="b", base_generation=4, parser_versions={"python": "v"})
    diff = BranchDiff(header=header, files=[DiffFile("a.py", "rec-a", new=False)],
                      edges=[{"_from": "blocks/k", "_to": "blocks/j", "relationshipType": "CALLS", "resolution": "import"}],
                      edge_tombstones=[("blocks/u", "blocks/v", "CALLS")])
    blobs = _Blobs()
    store = BranchDiffStore(graph, blobs)
    key = pointer_key(org, group, branch)
    try:
        with for_org(org, job="test"):
            assert await store.load(org, group, branch) is None
            first = await store.publish(diff, expected_document_id=None)
            assert await store.load(org, group, branch) == diff
            row = await graph.get_sync_point(key, CollectionNames.SYNC_POINTS.value, raise_on_error=True)
            assert (row["documentId"], row["baseGeneration"], row["branch"], row["orgId"]) == (first, 4, branch, org)

            header.branch_head = "h2"
            second = await store.publish(diff, expected_document_id=first)
            assert first not in blobs.docs and (await store.load(org, group, branch)).header.branch_head == "h2"
            with pytest.raises(PointerMoved):
                await store.publish(diff, expected_document_id=first)
            assert set(blobs.docs) == {second}, "the loser's document is purged"

            await store.mark_too_divergent(header, expected_document_id=second)
            with pytest.raises(TooDivergent):
                await store.load(org, group, branch)
            assert blobs.docs == {}
            third = await store.publish(diff, expected_document_id=None)     # "removing" is null on the store's row
            assert (await store.read_pointer(org, group, branch))["status"] == "ready" and set(blobs.docs) == {third}

            await store.remove(org, group, branch)     # fences the row (removing), purges, then deletes it
            assert await graph.get_sync_point(key, CollectionNames.SYNC_POINTS.value, raise_on_error=True) is None
            assert blobs.docs == {}
    finally:
        await graph.remove_sync_point(key, CollectionNames.SYNC_POINTS.value)
